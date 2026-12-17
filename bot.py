import html
import json
import os
import random
import sqlite3
import sys
import time
from datetime import date, datetime, timedelta

import primp
import requests
from dotenv import load_dotenv
from fast_flights import FlightQuery, Passengers, create_query
from selectolax.lexbor import LexborHTMLParser

load_dotenv()

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")
DB_PATH = os.getenv("DB_PATH", "historico_voos.db")

# Tempo máximo de varredura. Fica abaixo do timeout do job para o script
# terminar sozinho e o passo que salva o cache do SQLite sempre rodar.
MAX_RUNTIME_MIN = float(os.getenv("MAX_RUNTIME_MIN", "270"))

# Falhas seguidas antes de concluir que o Google bloqueou o IP do runner.
MAX_FALHAS_SEGUIDAS = int(os.getenv("MAX_FALHAS_SEGUIDAS", "12"))

# Queda mínima (R$) em relação ao último alerta para avisar de novo.
QUEDA_MINIMA_REALERTA = 30


def log(msg: str):
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


# ---------------------------------------------------------------- banco ---

def abrir_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS alertas_enviados (
            rota_id TEXT PRIMARY KEY,
            menor_preco REAL,
            atualizado_em TEXT
        )
    """)
    # rota_id = "ORIG-DEST_AAAA-MM-DD_AAAA-MM-DD": apaga viagens cuja ida já passou.
    hoje = date.today().isoformat()
    conn.execute("DELETE FROM alertas_enviados WHERE substr(rota_id, 9, 10) < ?", (hoje,))
    conn.commit()
    return conn


def deve_notificar(conn: sqlite3.Connection, rota_id: str, preco: float) -> bool:
    row = conn.execute(
        "SELECT menor_preco FROM alertas_enviados WHERE rota_id = ?", (rota_id,)
    ).fetchone()
    return row is None or preco <= row[0] - QUEDA_MINIMA_REALERTA


def registrar_alerta(conn: sqlite3.Connection, rota_id: str, preco: float):
    conn.execute("""
        INSERT INTO alertas_enviados (rota_id, menor_preco, atualizado_em)
        VALUES (?, ?, ?)
        ON CONFLICT(rota_id) DO UPDATE SET
            menor_preco = excluded.menor_preco,
            atualizado_em = excluded.atualizado_em
    """, (rota_id, preco, datetime.now().isoformat()))
    conn.commit()


# ------------------------------------------------------------- telegram ---

def enviar_telegram(mensagem: str) -> bool:
    """Envia a mensagem. Nunca derruba a varredura: retorna False se falhar."""
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        log("  [TELEGRAM] Token/chat não configurados; mensagem só no log:\n" + mensagem)
        return False

    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": mensagem,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    for tentativa in range(3):
        try:
            resp = requests.post(url, json=payload, timeout=15)
            if resp.status_code == 429:
                espera = resp.json().get("parameters", {}).get("retry_after", 5)
                time.sleep(espera + 1)
                continue
            if resp.ok:
                return True
            # Não imprime a URL: ela contém o token do bot.
            log(f"  [TELEGRAM] Erro {resp.status_code}: {resp.text[:200]}")
            return False
        except requests.RequestException as e:
            log(f"  [TELEGRAM] Falha de rede ({type(e).__name__}), tentativa {tentativa + 1}/3")
            time.sleep(3 * (tentativa + 1))
    return False


# ---------------------------------------------------------------- datas ---

def gerar_combinacoes_datas(meses: int, antecedencia_min: int, passo: int, duracoes: list):
    """Datas de ida numa grade fixa (múltiplos de `passo` dias no calendário).

    Com uma grade fixa, a mesma viagem tem o mesmo rota_id de um dia para o
    outro, e o histórico evita reenviar o mesmo alerta. Se as datas
    começassem sempre em "hoje + N", elas mudariam todo dia e nada se repetiria.
    """
    hoje = date.today()
    inicio = hoje + timedelta(days=antecedencia_min)
    limite = hoje + timedelta(days=meses * 30)

    resto = inicio.toordinal() % passo
    ida = inicio + timedelta(days=(passo - resto) % passo)

    combinacoes = []
    while ida <= limite:
        for duracao in duracoes:
            volta = ida + timedelta(days=duracao)
            combinacoes.append((ida.isoformat(), volta.isoformat(), duracao))
        ida += timedelta(days=passo)
    return combinacoes


# ---------------------------------------------------------------- busca ---

def montar_query(rota: dict, data_ida: str, data_volta: str):
    max_paradas = rota.get("max_paradas", 1)
    return create_query(
        flights=[
            FlightQuery(date=data_ida, from_airport=rota["origem"],
                        to_airport=rota["destino"], max_stops=max_paradas),
            FlightQuery(date=data_volta, from_airport=rota["destino"],
                        to_airport=rota["origem"], max_stops=max_paradas),
        ],
        trip="round-trip",
        seat="economy",
        passengers=Passengers(adults=1),
        currency="BRL",
    )


class PaginaInesperada(Exception):
    """O Google respondeu, mas não com a página de resultados."""


GOOGLE_FLIGHTS_URL = "https://www.google.com/travel/flights"
DEBUG_DIR = "debug"
MAX_PAGINAS_DEBUG = 3
_paginas_salvas = 0
_cliente = None


def cliente_http() -> primp.Client:
    """Uma única sessão para a varredura toda (reaproveita conexão e cookies)."""
    global _cliente
    if _cliente is None:
        _cliente = primp.Client(
            impersonate="chrome_145",
            impersonate_os="macos",
            referer=True,
            cookie_store=True,
            timeout=30,
        )
        # Cookie de consentimento: evita a tela "Antes de continuar no Google"
        # que aparece no lugar dos resultados para alguns IPs.
        _cliente.set_cookies("https://www.google.com", {
            "SOCS": "CAESHAgBEhJnd3NfMjAyNDA1MTUtMF9SQzIaAmVuIAEaBgiA_LyuBg",
            "CONSENT": "YES+",
        })
    return _cliente


def salvar_pagina_debug(html_txt: str, motivo: str):
    """Guarda as primeiras páginas inesperadas para conferir depois (artifact do Actions)."""
    global _paginas_salvas
    if _paginas_salvas >= MAX_PAGINAS_DEBUG:
        return
    _paginas_salvas += 1
    os.makedirs(DEBUG_DIR, exist_ok=True)
    caminho = os.path.join(DEBUG_DIR, f"pagina_{_paginas_salvas}_{motivo}.html")
    with open(caminho, "w", encoding="utf-8") as f:
        f.write(html_txt)


def classificar_pagina(url_final: str, html_txt: str) -> str:
    texto = html_txt[:20000].lower()
    if "consent.google" in url_final or "consent.google" in texto or "before you continue" in texto:
        return "consentimento"
    if "/sorry/" in url_final or "unusual traffic" in texto or "captcha" in texto:
        return "bloqueio"
    return "desconhecida"


def _pegar(obj, *indices):
    """obj[i][j]... sem estourar IndexError/TypeError quando o formato muda."""
    for i in indices:
        try:
            obj = obj[i]
        except (IndexError, KeyError, TypeError):
            return None
    return obj


def extrair_voos(html_txt: str, url_final: str) -> list:
    """Lê os voos dos dados embutidos na página do Google Voos.

    Mesma fonte que o parser do fast-flights usa (script ds:1), mas tolerante:
    voos sem preço ou campos faltando são ignorados em vez de derrubar a busca.
    Também lê os dois blocos de resultados (melhores voos e demais voos).
    """
    script = LexborHTMLParser(html_txt).css_first(r"script.ds\:1")
    js = script.text() if script is not None else ""
    if "data:" not in js:
        motivo = classificar_pagina(url_final, html_txt)
        salvar_pagina_debug(html_txt, motivo)
        raise PaginaInesperada(f"página sem resultados ({motivo})")

    dados = js.split("data:", 1)[1].rsplit(",", 1)[0]
    if dados.rstrip().endswith("errorHasStatus: true"):
        return []  # o Google não achou voos para essa busca
    payload = json.loads(dados)

    voos = []
    for bloco in (2, 3):
        itens = _pegar(payload, bloco, 0)
        if not isinstance(itens, list):
            continue
        for item in itens:
            preco = _pegar(item, 1, 0, 1)
            trechos = _pegar(item, 0, 2)
            cias = _pegar(item, 0, 1)
            if not isinstance(preco, (int, float)) or preco <= 0 or not isinstance(trechos, list):
                continue
            voos.append({
                "preco": float(preco),
                "paradas": max(len(trechos) - 1, 0),
                "cia": ", ".join(c for c in (cias or []) if isinstance(c, str)) or "?",
            })
    return voos


def consultar_voo(rota: dict, data_ida: str, data_volta: str):
    """Retorna o voo mais barato (dict) ou None se não houver voo.

    Erros de rede ou de leitura da página sobem como exceção.
    """
    query = montar_query(rota, data_ida, data_volta)
    params = {"tfs": query.to_str(), "hl": "en", "curr": "BRL"}
    resp = cliente_http().get(GOOGLE_FLIGHTS_URL, params=params)
    if resp.status_code != 200:
        motivo = "bloqueio" if resp.status_code in (403, 429) else f"http{resp.status_code}"
        salvar_pagina_debug(resp.text, motivo)
        raise PaginaInesperada(f"HTTP {resp.status_code} ({motivo})")

    max_paradas = rota.get("max_paradas", 1)
    candidatos = [v for v in extrair_voos(resp.text, str(resp.url))
                  if v["paradas"] <= max_paradas]
    if not candidatos:
        return None

    melhor = min(candidatos, key=lambda v: v["preco"])
    return {**melhor, "link": query.url()}


def montar_mensagem(rota: dict, achados: list) -> str:
    e = html.escape
    linhas = [
        "✈️ <b>TARIFA BAIXA ENCONTRADA!</b>",
        f"🌍 <b>Destino:</b> {e(rota['nome'])} ({rota['origem']} ⇄ {rota['destino']})",
        f"🎯 <b>Teto:</b> R$ {rota['preco_maximo_brl']:,.2f}\n",
    ]
    for item in achados:
        linhas.append(
            f"🗓️ <b>{item['ida']} a {item['volta']}</b> ({item['duracao']} dias)\n"
            f"💰 <b>R$ {item['preco']:,.2f}</b> | 🏢 {e(item['cia'])} ({item['paradas']} par.)\n"
            f"🔗 <a href=\"{e(item['link'])}\">Ver no Google Voos</a>\n"
        )
    return "\n".join(linhas)


# ----------------------------------------------------------------- main ---

def main() -> int:
    inicio = time.monotonic()
    prazo = inicio + MAX_RUNTIME_MIN * 60

    with open("config.json", "r", encoding="utf-8") as f:
        config = json.load(f)

    combinacoes = gerar_combinacoes_datas(
        meses=config.get("janela_meses", 4),
        antecedencia_min=config.get("dias_antecedencia_minima", 15),
        passo=config.get("passo_dias_busca", 8),
        duracoes=config.get("duracoes_dias", [7, 10]),
    )
    delay_min = config.get("delay_min_s", 5.0)
    delay_max = config.get("delay_max_s", 9.0)

    # Embaralha para que, se o tempo acabar, as rotas que ficaram de fora
    # variem a cada execução.
    rotas = list(config["rotas"])
    random.shuffle(rotas)

    conn = abrir_db()
    log(f"Iniciando varredura: {len(rotas)} destinos x {len(combinacoes)} janelas "
        f"= {len(rotas) * len(combinacoes)} consultas (limite {MAX_RUNTIME_MIN:.0f} min).")

    falhas_seguidas = 0
    total_alertas = consultas = achados_total = 0
    bloqueado = sem_tempo = False

    for idx, rota in enumerate(rotas, 1):
        if bloqueado or sem_tempo:
            break
        log(f"[{idx}/{len(rotas)}] {rota['nome']} ({rota['origem']}->{rota['destino']}) "
            f"| Teto: R$ {rota['preco_maximo_brl']}")
        achados_rota = []

        for data_ida, data_volta, duracao in combinacoes:
            if time.monotonic() > prazo:
                sem_tempo = True
                log("  [TEMPO] Limite de execução atingido; encerrando com o que já foi visto.")
                break

            consultas += 1
            try:
                voo = consultar_voo(rota, data_ida, data_volta)
                falhas_seguidas = 0
            except Exception as e:
                falhas_seguidas += 1
                log(f"  [AVISO] Falha em {data_ida}->{data_volta}: {type(e).__name__}: {str(e)[:150]}")
                if falhas_seguidas >= MAX_FALHAS_SEGUIDAS:
                    bloqueado = True
                    log(f"  [ABORTANDO] {falhas_seguidas} falhas seguidas: provável bloqueio do Google.")
                    break
                if falhas_seguidas % 3 == 0:
                    espera = min(60 * 2 ** (falhas_seguidas // 3 - 1), 300)
                    log(f"  [BACKOFF] Pausando {espera}s...")
                    time.sleep(espera)
                continue
            finally:
                time.sleep(random.uniform(delay_min, delay_max))

            if voo and voo["preco"] <= rota["preco_maximo_brl"]:
                achados_total += 1
                log(f"  [ACHADO!] {data_ida} a {data_volta} ({duracao}d): "
                    f"R$ {voo['preco']:,.2f} ({voo['cia']})")
                rota_id = f"{rota['origem']}-{rota['destino']}_{data_ida}_{data_volta}"
                if deve_notificar(conn, rota_id, voo["preco"]):
                    achados_rota.append({"rota_id": rota_id, "ida": data_ida, "volta": data_volta,
                                         "duracao": duracao, **voo})

        if achados_rota:
            achados_rota.sort(key=lambda x: x["preco"])
            top = achados_rota[:5]
            if enviar_telegram(montar_mensagem(rota, top)):
                # Só grava no histórico depois do envio dar certo; se falhar,
                # tenta de novo na próxima execução.
                for item in top:
                    registrar_alerta(conn, item["rota_id"], item["preco"])
                total_alertas += 1
                log(f"  -> Alerta enviado no Telegram para {rota['nome']}!")

    conn.close()
    minutos = (time.monotonic() - inicio) / 60
    log(f"Varredura concluída em {minutos:.0f} min | consultas: {consultas} | "
        f"abaixo do teto: {achados_total} | alertas enviados: {total_alertas}")

    if bloqueado:
        enviar_telegram("⚠️ <b>Flight Hunter</b>: varredura interrompida por falhas seguidas "
                        "(o Google pode ter bloqueado o runner). Confira o log do GitHub Actions.")
        return 1  # Deixa o job vermelho no Actions (e o GitHub te avisa por e-mail).
    return 0


if __name__ == "__main__":
    sys.exit(main())