"""Painel do agente: uma página no navegador que mostra e controla tudo num lugar só.

- Estado: placa de vídeo, memória e processador; Ollama e OmniRoute no ar; agentes
  ligados e quem está trabalhando agora.
- Conversa: o pedido passa pelo Maestro, igual ao Claude e à voz, e a resposta volta com
  a rota (comando direto, Ollama local, OmniRoute ou "precisa do Claude").
- Microfone: o mesmo liga/desliga do atalho Ctrl+Alt+F.
- Histórico, economia de tokens e projetos.

Só biblioteca padrão (http.server), igual ao resto do agente, e só escuta em 127.0.0.1.
"""

from __future__ import annotations

import json
import logging
import subprocess
import sys
import urllib.error
import urllib.request
import webbrowser
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from agente import atividade, celular, economia, historico, interruptor
from agente.config import Config, carregar_config

logger = logging.getLogger(__name__)

PORTA_PADRAO = 8899
MAX_CORPO = 120 * 1024 * 1024  # até 20 fotos do celular em base64
PASTA_WEB = Path(__file__).resolve().parent / "web_painel"
PASTA_ICONES = Path(__file__).resolve().parent / "icones"
# Servidos também para o celular antes de parear (não têm nada pessoal).
ARQUIVOS_PUBLICOS: dict[str, tuple[Path, str]] = {
    "/manifest.webmanifest": (PASTA_WEB / "manifest.webmanifest", "application/manifest+json"),
    "/sw.js": (PASTA_WEB / "sw.js", "text/javascript; charset=utf-8"),
    "/icone-192.png": (PASTA_ICONES / "app-192.png", "image/png"),
    "/icone-512.png": (PASTA_ICONES / "app-512.png", "image/png"),
}
TIMEOUT_SONDA_S = 1.5

# Agentes que dá pra ligar e desligar no painel e o arquivo de pausa de cada um
# (o mesmo que a bandeja e o Maestro já usam).
AGENTES: list[dict[str, str]] = [
    {
        "nome": "Maestro",
        "descricao": "Recebe cada pedido e escolhe quem resolve.",
        "pausa": "maestro-pausado",
    },
    {
        "nome": "Porteiro",
        "descricao": "Resolve o simples no PC ou na IA grátis; o resto vai ao Claude.",
        "pausa": "porteiro-pausado",
    },
    {
        "nome": "Memória",
        "descricao": "Indexa os projetos e entrega só os trechos que importam.",
        "pausa": "memoria-pausada",
    },
    {
        "nome": "Revisor",
        "descricao": "Lint, tipos e testes; trava commit com senha ou conflito.",
        "pausa": "revisor-pausado",
    },
    {
        "nome": "Braço",
        "descricao": "Navegador e tela. Pede confirmação antes de enviar ou pagar.",
        "pausa": "",  # usa a parada de emergência do Braço
    },
]


# --- uso do OmniRoute pelo painel ----------------------------------------------------------


def _arquivo_uso(cfg: Config) -> Path:
    return cfg.pasta_dados / "painel_uso.json"


def ler_uso(cfg: Config) -> dict[str, int]:
    """Tokens somados por provedor desde sempre (só o que passou por este painel)."""
    try:
        return dict(json.loads(_arquivo_uso(cfg).read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError):
        return {}


def registrar_uso(cfg: Config, provedor: str, tokens: int) -> None:
    if not provedor or tokens <= 0:
        return
    uso = ler_uso(cfg)
    uso[provedor] = uso.get(provedor, 0) + tokens
    try:
        cfg.pasta_dados.mkdir(parents=True, exist_ok=True)
        _arquivo_uso(cfg).write_text(json.dumps(uso), encoding="utf-8")
    except OSError as exc:
        logger.warning("não consegui gravar o uso do painel: %s", exc)


def provedores_configurados(cfg: Config) -> list[str]:
    """Provedores na fila do OmniRoute (cfg.omniroute.modelos), sem repetir, na ordem."""
    vistos: list[str] = []
    for modelo in cfg.omniroute.modelos:
        provedor = modelo.split("/", 1)[0]
        if provedor not in vistos:
            vistos.append(provedor)
    return vistos


# --- estado ---------------------------------------------------------------------------------


def _get_json(url: str) -> Any:  # noqa: ANN401 - JSON de qualquer formato
    with urllib.request.urlopen(url, timeout=TIMEOUT_SONDA_S) as r:  # noqa: S310 - só localhost
        return json.loads(r.read().decode("utf-8"))


def servicos(cfg: Config) -> dict[str, Any]:
    """Ollama e OmniRoute no ar, e quais modelos estão carregados na placa agora."""
    ollama, carregados = False, []
    try:
        dados = _get_json(f"{cfg.ollama_url}/api/ps")
        ollama = True
        carregados = [m.get("name", "") for m in dados.get("models", [])]
    except (OSError, ValueError):
        pass
    omniroute = False
    if cfg.omniroute.ligado:
        try:
            _get_json(f"{cfg.omniroute.url.rstrip('/')}/models")
            omniroute = True
        except urllib.error.HTTPError:  # respondeu (ex.: 401 sem chave): está no ar
            omniroute = True
        except (OSError, ValueError):
            pass
    return {
        "ollama": ollama,
        "modelos_carregados": carregados,
        "omniroute": omniroute,
        "omniroute_configurado": cfg.omniroute.ligado,
    }


def _pausa_braco() -> Path:
    from agente.braco import seguranca

    return seguranca.SINAL_PARADA


def agente_ligado(cfg: Config, nome: str) -> bool:
    for a in AGENTES:
        if a["nome"] == nome:
            arquivo = cfg.pasta_dados / a["pausa"] if a["pausa"] else _pausa_braco()
            return not arquivo.exists()
    raise KeyError(nome)


def alternar_agente(cfg: Config, nome: str, ligar: bool) -> None:
    for a in AGENTES:
        if a["nome"] == nome:
            arquivo = cfg.pasta_dados / a["pausa"] if a["pausa"] else _pausa_braco()
            if ligar:
                arquivo.unlink(missing_ok=True)
            else:
                arquivo.parent.mkdir(parents=True, exist_ok=True)
                arquivo.write_text("pausado", encoding="utf-8")
            return
    raise KeyError(nome)


def estado_agentes(cfg: Config) -> list[dict[str, Any]]:
    trabalhando = atividade.ativos(cfg.pasta_dados)
    return [
        {
            "nome": a["nome"],
            "descricao": a["descricao"],
            "ligado": agente_ligado(cfg, a["nome"]),
            "trabalhando": a["nome"] in trabalhando,
        }
        for a in AGENTES
    ]


def recursos_agora() -> dict[str, float]:
    from agente import recursos

    u = recursos.medir()
    return {
        "vram_usada_gb": round(u.vram_usada_gb, 1),
        "vram_total_gb": round(u.vram_total_gb, 1),
        "ram_usada_gb": round(u.ram_usada_gb, 1),
        "ram_total_gb": round(u.ram_total_gb, 1),
        "cpu_pct": round(u.cpu_pct),
    }


# --- economia e projetos --------------------------------------------------------------------


def resumo_economia(cfg: Config, hoje: datetime | None = None) -> dict[str, Any]:
    """Total, últimos 30 dias (um valor por dia) e por tipo de tarefa."""
    hoje = hoje or datetime.now()
    por_dia: dict[str, int] = defaultdict(int)
    por_tipo: Counter[str] = Counter()
    try:
        linhas = (cfg.pasta_logs / "economia.jsonl").read_text(encoding="utf-8").splitlines()
    except OSError:
        linhas = []
    for bruto in linhas:
        try:
            item = json.loads(bruto)
            tokens = int(item["tokens_poupados"])
            por_dia[str(item["quando"])[:10]] += tokens
            por_tipo[str(item.get("tarefa", "outros"))] += tokens
        except (json.JSONDecodeError, KeyError, TypeError, ValueError):
            continue
    dias = [(hoje - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(29, -1, -1)]
    return {
        "total": economia.total(cfg),
        "dias": [{"dia": d, "tokens": por_dia.get(d, 0)} for d in dias],
        "por_tipo": [{"tipo": t, "tokens": n} for t, n in por_tipo.most_common(8)],
    }


def listar_projetos(cfg: Config) -> list[dict[str, str]]:
    """Pastas dentro das pastas liberadas (cada uma é um projeto), mais recentes primeiro."""
    achados: list[tuple[float, Path]] = []
    for raiz in cfg.pastas_permitidas:
        try:
            for p in raiz.iterdir():
                if p.is_dir() and not p.name.startswith("."):
                    achados.append((p.stat().st_mtime, p))
        except OSError:
            continue
    achados.sort(reverse=True)
    return [
        {
            "nome": p.name,
            "caminho": str(p),
            "git": "sim" if (p / ".git").exists() else "não",
            "alterado": datetime.fromtimestamp(t).strftime("%d/%m/%Y"),
        }
        for t, p in achados[:40]
    ]


# --- voz ------------------------------------------------------------------------------------


def voz_gravando() -> bool:
    try:
        from agente.voz import atalho_voz
    except ImportError:  # voz não instalada (extra opcional)
        return False
    return atalho_voz.gravando_agora() is not None


def alternar_voz() -> bool:
    """Mesmo efeito do Ctrl+Alt+F. Devolve True se começou a gravar, False se mandou parar."""
    from agente.voz import atalho_voz

    pid = atalho_voz.gravando_agora()
    if pid is not None:
        atalho_voz.pedir_para_parar(pid)
        return False
    python = Path(sys.executable)
    if sys.platform == "win32" and python.with_name("pythonw.exe").exists():
        python = python.with_name("pythonw.exe")  # sem janela preta piscando
    log = _log_voz()
    subprocess.Popen(  # noqa: S603 - o próprio Python do agente
        [str(python), "-m", "agente.voz.atalho_voz"],
        stdout=log,
        stderr=log,
        start_new_session=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if log is not subprocess.DEVNULL:
        log.close()  # o filho ficou com a própria cópia
    return True


def _log_voz() -> Any:  # noqa: ANN401 - arquivo aberto ou DEVNULL
    """Arquivo onde a gravação escreve os erros (antes iam para o nada)."""
    try:
        pasta = Path(carregar_config().pasta_logs)
        pasta.mkdir(parents=True, exist_ok=True)
        return (pasta / "voz.log").open("a", encoding="utf-8")
    except (OSError, ValueError):
        return subprocess.DEVNULL


_atalho_voz_ligado = ""


def ligar_atalho_voz(atalho: str) -> bool:
    """No Windows o próprio painel escuta o atalho de voz (Ctrl+Alt+F) enquanto está no ar.
    No Linux quem faz isso é o atalho do GNOME, que roda o mesmo script."""
    global _atalho_voz_ligado
    if sys.platform != "win32":
        return False
    from agente import atalho as atalho_win

    if _atalho_voz_ligado:
        atalho_win.cancelar(_atalho_voz_ligado)
        _atalho_voz_ligado = ""
    if not atalho:
        return False

    def apertou() -> None:
        logger.info("atalho de voz %s apertado", atalho)
        alternar_voz()

    try:
        ok = atalho_win.registrar(atalho, apertou)
    except ValueError:
        logger.warning("atalho de voz inválido no Windows: %s", atalho)
        return False
    if ok:
        _atalho_voz_ligado = atalho
        logger.info("atalho de voz %s ligado", atalho)
    return ok


# --- servidor -------------------------------------------------------------------------------


def _celular_atual(cfg: Config) -> Any:  # noqa: ANN401 - Celular
    """Lê o bloco celular do config.yaml a cada pedido de fora: `agente celular --ligar`
    vale na hora, sem reabrir o painel."""
    try:
        return carregar_config().celular
    except Exception:  # noqa: BLE001 - config ilegível: fica com o que já estava carregado
        return cfg.celular


class _Handler(BaseHTTPRequestHandler):
    cfg: Config

    def log_message(self, formato: str, *args: object) -> None:
        logger.debug("painel_web: " + formato, *args)

    def _enviar_json(self, corpo: Any, codigo: int = 200) -> None:  # noqa: ANN401
        dados = json.dumps(corpo, ensure_ascii=False).encode("utf-8")
        self.send_response(codigo)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(dados)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(dados)

    def _enviar_arquivo(self, caminho: Path, tipo: str) -> None:
        dados = caminho.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", tipo)
        self.send_header("Content-Length", str(len(dados)))
        self.end_headers()
        self.wfile.write(dados)

    def _locais(self) -> set[str]:
        porta = int(getattr(self.server, "server_port", 0))
        return {f"127.0.0.1:{porta}", f"localhost:{porta}"}

    def _remoto(self) -> bool:
        """True se o pedido veio de fora do PC (o `tailscale serve` marca os cabeçalhos)."""
        h = self.headers
        if any(h.get(n) for n in ("X-Forwarded-For", "X-Forwarded-Host", "Tailscale-User-Login")):
            return True
        return h.get("Host", "") not in self._locais()

    def _host_remoto_ok(self) -> bool:
        """Só o endereço do PC no Tailscale, configurado em celular.endereco, entra."""
        cel = _celular_atual(self.cfg)
        if not (cel.ligado and cel.endereco):
            return False
        host = (self.headers.get("X-Forwarded-Host") or self.headers.get("Host", "")).lower()
        if host.removesuffix(":443") != cel.endereco:
            return False
        origem = self.headers.get("Origin")
        return origem is None or origem.lower() == f"https://{cel.endereco}"

    def _sessao(self) -> str:
        for parte in self.headers.get("Cookie", "").split(";"):
            nome, _, valor = parte.strip().partition("=")
            if nome == celular.COOKIE:
                return valor
        return ""

    def _de_fora(self) -> bool:
        """True se o pedido deve ser recusado.

        No PC: bloqueia outro site aberto no navegador (CSRF) e nomes falsos apontando
        para 127.0.0.1 (DNS rebinding): o Host tem de ser o do painel e, se o navegador
        mandar Origin, ela também. Pelo celular: só o endereço do Tailscale configurado e
        com o cookie do pareamento.
        """
        if self._remoto():
            return not (self._host_remoto_ok() and celular.sessao_valida(self.cfg, self._sessao()))
        if self.headers.get("Host", "") not in self._locais():
            return True
        origem = self.headers.get("Origin")
        return origem is not None and origem not in {f"http://{h}" for h in self._locais()}

    def _tailscale_para_aviso(self) -> dict[str, Any] | None:
        """Estado do Tailscale para o aviso "ligue o Tailscale" (só no PC, só com o
        celular configurado)."""
        if self._remoto() or not _celular_atual(self.cfg).ligado:
            return None
        from agente import envios

        estado = envios.estado_tailscale(int(getattr(self.server, "server_port", PORTA_PADRAO)))
        # com o Tailscale ligado, a faixa do PC mostra como entrar pelo celular
        estado["endereco"] = _celular_atual(self.cfg).endereco
        estado["codigo"] = celular.ler(self.cfg)["codigo"]
        return estado

    def _publico(self) -> bool:
        """Arquivos que o celular pode baixar antes de parear (tela do código e ícones)."""
        if not self._remoto():
            return False
        return self._host_remoto_ok() and self.path.split("?")[0] in ARQUIVOS_PUBLICOS

    def _transcrever(self, corpo: dict[str, Any]) -> None:
        from agente import atividade as ativ
        from agente import envios
        from agente.executor import ErroExecucao
        from agente.llm import ClienteOllama, ErroOllama

        arquivos = corpo.get("arquivos")
        if not isinstance(arquivos, list):
            self._enviar_json({"erro": "nenhuma imagem enviada"}, 400)
            return
        try:
            with ativ.trabalhando(self.cfg.pasta_dados, "Cérebro"):
                texto = envios.transcrever_envio(
                    self.cfg, ClienteOllama.de_config(self.cfg), arquivos,
                    str(corpo.get("foco", "")),
                )
        except (ErroExecucao, ErroOllama) as exc:
            self._enviar_json({"erro": str(exc)}, 400)
            return
        self._enviar_json({"texto": texto})

    def _ouvir(self, corpo: dict[str, Any]) -> None:
        from agente import envios
        from agente.executor import ErroExecucao

        try:
            texto = envios.ouvir_envio(
                self.cfg, str(corpo.get("audio", "")), str(corpo.get("tipo", ""))
            )
        except ErroExecucao as exc:
            self._enviar_json({"erro": str(exc)}, 400)
            return
        self._enviar_json({"texto": texto})

    def _parear(self) -> None:
        try:
            codigo = str(self._ler_corpo().get("codigo", ""))
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
            codigo = ""
        sessao = celular.parear(self.cfg, codigo)
        if not sessao:
            self._enviar_json({"erro": "código errado"}, 403)
            return
        dados = b'{"ok": true}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(dados)))
        self.send_header(
            "Set-Cookie",
            f"{celular.COOKIE}={sessao}; Path=/; Max-Age=31536000; "
            "HttpOnly; Secure; SameSite=Strict",
        )
        self.end_headers()
        self.wfile.write(dados)

    def _ler_corpo(self) -> dict[str, Any]:
        tamanho = int(self.headers.get("Content-Length", "0"))
        if tamanho > MAX_CORPO:
            raise ValueError("pedido grande demais")
        corpo = json.loads(self.rfile.read(tamanho).decode("utf-8") or "{}")
        if not isinstance(corpo, dict):
            raise ValueError("corpo não é um objeto")
        return corpo

    def do_GET(self) -> None:  # noqa: N802 - nome exigido pelo http.server
        cfg = self.cfg
        caminho = self.path.split("?")[0]
        if caminho in ARQUIVOS_PUBLICOS and (self._publico() or not self._de_fora()):
            arquivo, tipo = ARQUIVOS_PUBLICOS[caminho]
            self._enviar_arquivo(arquivo, tipo)
            return
        if self._de_fora():
            if self._remoto() and self._host_remoto_ok() and caminho in ("/", "/index.html"):
                self._enviar_arquivo(PASTA_WEB / "parear.html", "text/html; charset=utf-8")
                return
            self.send_error(403)
            return
        if self.path in ("/", "/index.html"):
            self._enviar_arquivo(PASTA_WEB / "index.html", "text/html; charset=utf-8")
        elif self.path == "/api/estado":
            uso = ler_uso(cfg)
            self._enviar_json(
                {
                    "recursos": recursos_agora(),
                    "servicos": servicos(cfg),
                    "agentes": estado_agentes(cfg),
                    "desligado": interruptor.desligado(cfg),
                    "remoto": self._remoto(),
                    "tailscale": self._tailscale_para_aviso(),
                    "voz_gravando": voz_gravando(),
                    "tokens_poupados": economia.total(cfg),
                    "omniroute_uso": [
                        {"nome": p, "tokens": uso.get(p, 0)} for p in provedores_configurados(cfg)
                    ],
                }
            )
        elif self.path == "/api/historico":
            registros = [
                {
                    "quando": r.quando,
                    "pedido": r.pedido,
                    "agente": r.agente,
                    "destino": r.destino,
                    "resposta": r.resposta_completa or r.resumo,
                    "segundos": r.segundos,
                    "tokens_poupados": r.tokens_poupados,
                }
                for r in historico.ler(cfg, limite=200)
            ]
            self._enviar_json({"registros": registros})
        elif self.path == "/api/economia":
            self._enviar_json(resumo_economia(cfg))
        elif self.path == "/api/projetos":
            self._enviar_json({"projetos": listar_projetos(cfg)})
        elif self.path == "/api/config":
            self._enviar_json(estado_config(cfg))
        elif self.path == "/api/celular":
            if self._remoto():  # o código só aparece no próprio PC
                self.send_error(403)
                return
            cel = _celular_atual(cfg)
            codigo = celular.ler(cfg)["codigo"]
            self._enviar_json({"ligado": cel.ligado, "endereco": cel.endereco, "codigo": codigo})
        elif self.path == "/api/tdah":
            self._enviar_json(estado_tdah(cfg))
        else:
            self.send_error(404)

    def do_POST(self) -> None:  # noqa: N802
        tipo = self.headers.get("Content-Type", "").split(";")[0].strip()
        if tipo != "application/json":
            # formulário de outro site não consegue mandar application/json sem permissão
            self.send_error(403)
            return
        if self.path == "/api/parear" and self._remoto() and self._host_remoto_ok():
            self._parear()
            return
        if self._de_fora():
            self.send_error(403)
            return
        if self._remoto() and (self.path.startswith("/api/config/") or self.path == "/api/voz"):
            # pelo celular não dá para mudar pastas liberadas, logins nem ligar o microfone
            self._enviar_json({"erro": "isso só pode ser feito no computador"}, 403)
            return
        try:
            corpo = self._ler_corpo()
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
            self._enviar_json({"erro": "pedido inválido"}, 400)
            return
        if self.path in ("/api/transcrever", "/api/ouvir") and interruptor.desligado(self.cfg):
            self._enviar_json({"erro": "O agente está desligado. Toque em Acordar Agente."}, 409)
            return
        if self.path == "/api/transcrever":
            self._transcrever(corpo)
            return
        if self.path == "/api/ouvir":
            self._ouvir(corpo)
            return
        if self.path == "/api/tailscale/ligar":
            if self._remoto():
                self._enviar_json({"erro": "isso só pode ser feito no computador"}, 403)
                return
            from agente import envios

            porta = int(getattr(self.server, "server_port", PORTA_PADRAO))
            self._enviar_json(envios.ligar_tailscale(porta))
            return
        if self.path == "/api/acordar":
            interruptor.acordar(self.cfg)
            self._enviar_json({"desligado": False})
        elif self.path == "/api/desligar":
            interruptor.desligar(self.cfg)
            self._enviar_json({"desligado": True})
        elif self.path == "/api/perguntar" and interruptor.desligado(self.cfg):
            self._enviar_json(
                {
                    "agente": "Agente",
                    "destino": "comando",
                    "resposta": "O agente está desligado. Toque em Acordar Agente para ligar.",
                }
            )
        elif self.path == "/api/perguntar":
            mensagem = str(corpo.get("mensagem", "")).strip()
            if not mensagem:
                self._enviar_json({"erro": "mensagem vazia"}, 400)
                return
            from agente import maestro
            from agente.llm import ClienteOllama

            r = maestro.perguntar(
                self.cfg,
                ClienteOllama.de_config(self.cfg),
                mensagem,
                encaminhar=lambda _p: "Isso precisa do Claude: peça no Claude Code.",
            )
            self._enviar_json({"agente": r.agente, "destino": r.destino, "resposta": r.resposta})
        elif self.path == "/api/agente":
            try:
                alternar_agente(self.cfg, str(corpo["nome"]), bool(corpo["ligado"]))
            except KeyError:
                self._enviar_json({"erro": "agente desconhecido"}, 400)
                return
            self._enviar_json({"agentes": estado_agentes(self.cfg)})
        elif self.path == "/api/voz":
            self._enviar_json({"gravando": alternar_voz()})
        elif self.path.startswith("/api/config/"):
            _config_post(self, self.path.removeprefix("/api/config/"), corpo)
        elif self.path.startswith("/api/tdah/"):
            _tdah_post(self, self.path.removeprefix("/api/tdah/"), corpo)
        else:
            self.send_error(404)


def _recarregar(handler: type[_Handler]) -> Config:
    """Lê o config.yaml de novo depois de uma mudança feita pelo painel."""
    handler.cfg = carregar_config()
    return handler.cfg


def _config_post(self: _Handler, acao: str, corpo: dict[str, Any]) -> None:
    from agente import configuracoes as conf
    from agente.config import caminho_config

    try:
        if acao == "entrar":
            ok = conf.entrar(str(corpo.get("servico", "")))
            aviso = "" if ok else "Não achei um terminal para abrir."
            self._enviar_json({"ok": ok, "aviso": aviso})
        elif acao == "registrar-claude":
            self._enviar_json({"ok": True, "linhas": conf.registrar_no_claude()})
        elif acao == "omniroute":
            modelos = corpo.get("modelos") or []
            if not isinstance(modelos, list):
                raise ValueError("modelos precisa ser uma lista")
            lista = [str(m) for m in modelos]
            conf.salvar_omniroute(caminho_config(), bool(corpo.get("ligado")), lista)
            _recarregar(type(self))
            self._enviar_json(estado_config(self.cfg))
        elif acao == "omniroute-testar":
            from agente import nuvem

            r = nuvem.perguntar(self.cfg, "Responda só com a palavra: ok", "Responda curto.")
            self._enviar_json({"ok": r is not None, "modelo": r.modelo if r else ""})
        elif acao == "pastas":
            pastas = corpo.get("pastas") or []
            if not isinstance(pastas, list):
                raise ValueError("pastas precisa ser uma lista")
            conf.salvar_pastas(caminho_config(), [str(p) for p in pastas])
            _recarregar(type(self))
            self._enviar_json(estado_config(self.cfg))
        elif acao == "escolher-pasta":
            self._enviar_json({"pasta": conf.escolher_pasta()})
        elif acao == "atalho":
            atalho = conf.aplicar_atalho(str(corpo.get("atalho", "")), caminho_config())
            if sys.platform == "win32":
                _recarregar(type(self))
                if not ligar_atalho_voz(atalho):
                    raise RuntimeError(f"o Windows recusou {atalho} (outro programa já usa?)")
            self._enviar_json({"ok": True, "atalho": atalho})
        else:
            self.send_error(404)
    except (KeyError, ValueError, RuntimeError, OSError) as exc:
        self._enviar_json({"erro": str(exc)}, 400)



def estado_tdah(cfg: Config) -> dict[str, Any]:
    """Modo TDAH: ligado ou não, o que precisa para funcionar e (se ligado) os projetos."""
    import shutil

    from agente import projetos_tdah as pt
    from agente.textos_tdah import t

    modo = pt.modo_atual(cfg)
    requisitos = [
        {"nome": t("req_pastas"), "ok": bool(cfg.pastas_permitidas)},
        {"nome": t("req_git"), "ok": shutil.which("git") is not None},
        {"nome": t("req_ollama"), "ok": servicos(cfg)["ollama"]},
    ]
    projetos = pt.escanear(cfg, parado_horas=modo.parado_horas) if modo.ligado else []
    return {
        "ligado": modo.ligado,
        "parado_horas": modo.parado_horas,
        "requisitos": requisitos,
        "projetos": projetos,
    }


def _tdah_post(self: _Handler, acao: str, corpo: dict[str, Any]) -> None:
    from agente import projetos_tdah as pt
    from agente.config import caminho_config
    from agente.textos_tdah import t

    caminho = str(corpo.get("caminho", ""))
    try:
        if acao == "ligar":
            horas = pt.horas_validas(corpo.get("parado_horas", 2.0))
            pt.salvar_modo(caminho_config(), bool(corpo.get("ligado")), horas)
            self._enviar_json(estado_tdah(self.cfg))
            return
        if not pt.modo_atual(self.cfg).ligado:
            raise ValueError(t("erro_desligado"))
        horas = pt.modo_atual(self.cfg).parado_horas
        if acao == "nome":
            nomes = [p["nome"] for p in pt.escanear_rapido(self.cfg, horas)]
            self._enviar_json({"parecidos": pt.parecidos(str(corpo.get("nome", "")), nomes)})
            return
        if acao == "semanal":
            self._enviar_json({"texto": pt.resumo_semanal(pt.escanear_rapido(self.cfg, horas))})
            return
        projetos = pt.escanear_rapido(self.cfg, horas)
        projeto = next((p for p in projetos if p["caminho"] == caminho), None)
        if projeto is None:
            raise ValueError(t("erro_nao_achado"))
        if acao == "contexto":
            self._enviar_json({"texto": pt.contexto(projeto)})
        elif acao == "detalhes":
            self._enviar_json(pt.detalhes(self.cfg, caminho, bool(corpo.get("refazer"))))
        elif acao == "visto":
            pt.marcar_visto(self.cfg, caminho)
            self._enviar_json({"ok": True})
        elif acao == "ficha":
            self._enviar_json({"arquivo": str(pt.criar_ficha(self.cfg, caminho))})
        elif acao == "resumir":
            texto = pt.resumir_commits(self.cfg, caminho)
            self._enviar_json({"texto": texto or t("sem_resumo")})
        else:
            self.send_error(404)
    except (ValueError, OSError) as exc:
        self._enviar_json({"erro": str(exc)}, 400)


def _caminho_config() -> Path:
    from agente.config import caminho_config

    return caminho_config()


def estado_config(cfg: Config) -> dict[str, Any]:
    from agente import configuracoes as conf

    return {
        "claude": conf.status_claude(),
        "github": conf.status_github(),
        "omniroute": {
            "no_ar": _omniroute_no_ar(cfg),
            "ligado": cfg.omniroute.ligado,
            "modelos": list(cfg.omniroute.modelos),
            "painel": cfg.omniroute.url.rsplit("/v1", 1)[0],
        },
        "atalho": {**conf.atalho_atual(_caminho_config()), "sugerido": conf.ATALHO_SUGERIDO},
        "pastas": [str(p) for p in cfg.pastas_permitidas],
    }


def _omniroute_no_ar(cfg: Config) -> bool:
    try:
        _get_json(f"{cfg.omniroute.url.rstrip('/')}/models")
        return True
    except urllib.error.HTTPError:
        return True
    except (OSError, ValueError):
        return False


def no_ar(porta: int = PORTA_PADRAO) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{porta}/api/projetos", timeout=1):  # noqa: S310
            return True
    except OSError:
        return False


def criar_servidor(cfg: Config, porta: int = PORTA_PADRAO) -> ThreadingHTTPServer:
    """Servidor do painel, sempre só em 127.0.0.1 (o celular chega pelo tailscale serve).

    O agente começa desligado: quem liga é o botão "Acordar Agente".
    """
    interruptor.desligar(cfg)
    handler = type("Handler", (_Handler,), {"cfg": cfg})
    return ThreadingHTTPServer(("127.0.0.1", porta), handler)


def servir(cfg: Config | None = None, porta: int = PORTA_PADRAO, abrir: bool = True) -> None:
    """Sobe o painel e (opcional) já abre o navegador padrão. Bloqueia a thread atual."""
    cfg = cfg or carregar_config()
    servidor = criar_servidor(cfg, porta)
    if cfg.voz.atalho:
        ligar_atalho_voz(cfg.voz.atalho)
    from agente import projetos_tdah

    projetos_tdah.vigiar(cfg)  # só trabalha quando o Modo TDAH está ligado
    if abrir:
        webbrowser.open(f"http://127.0.0.1:{porta}")
    logger.info("painel web em http://127.0.0.1:%d", porta)
    try:
        servidor.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        servidor.server_close()


def abrir() -> None:
    """O que o atalho "Agente local" faz: sobe o painel (se não estiver no ar) e abre o
    navegador padrão nele. Funciona igual no Linux e no Windows."""
    if no_ar():
        webbrowser.open(f"http://127.0.0.1:{PORTA_PADRAO}")
        return
    servir(abrir=True)


def main() -> None:
    handlers: list[logging.Handler] = []
    if sys.stderr is not None:  # o .exe sem console do Windows não tem stderr
        handlers.append(logging.StreamHandler())
    try:
        pasta = Path(carregar_config().pasta_logs)
        pasta.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(pasta / "painel.log", encoding="utf-8"))
    except (OSError, ValueError):
        pass
    logging.basicConfig(level=logging.INFO, handlers=handlers or None,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    if "--sem-navegador" in sys.argv[1:]:  # logon do Windows: só sobe o painel e o atalho
        if not no_ar():
            servir(abrir=False)
        return
    abrir()


if __name__ == "__main__":
    main()
