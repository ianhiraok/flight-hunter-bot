import html
import json
import os
import random
import sqlite3
import sys
import time
from datetime import date, datetime, timedelta
from urllib.parse import quote

import requests
from dotenv import load_dotenv

load_dotenv()

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")
TRAVELPAYOUTS_TOKEN = os.getenv("TRAVELPAYOUTS_TOKEN")
DB_PATH = os.getenv("DB_PATH", "historico_voos.db")

API_URL = "https://api.travelpayouts.com/aviasales/v3/prices_for_dates"

# Tempo máximo da varredura (o job do Actions tem timeout maior que isto).
MAX_RUNTIME_MIN = float(os.getenv("MAX_RUNTIME_MIN", "25"))

# Falhas seguidas da API antes de desistir da execução.
MAX_FALHAS_SEGUIDAS = int(os.getenv("MAX_FALHAS_SEGUIDAS", "8"))

# Queda mínima (R$) em relação ao último alerta da mesma viagem para avisar de novo.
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

def janela_de_busca(config: dict):
    """Primeiro e último dia de ida aceitos, e os meses (AAAA-MM) que cobrem esse intervalo."""
    hoje = date.today()
    inicio = hoje + timedelta(days=config.get("dias_antecedencia_minima", 15))
    limite = hoje + timedelta(days=config.get("janela_meses", 4) * 30)

    meses = []
    ano, mes = inicio.year, inicio.month
    while (ano, mes) <= (limite.year, limite.month):
        meses.append(f"{ano:04d}-{mes:02d}")
        ano, mes = (ano + 1, 1) if mes == 12 else (ano, mes + 1)
    return inicio, limite, meses


def mes_seguinte(aaaa_mm: str) -> str:
    ano, mes = map(int, aaaa_mm.split("-"))
    ano, mes = (ano + 1, 1) if mes == 12 else (ano, mes + 1)
    return f"{ano:04d}-{mes:02d}"


def faixa_de_duracao(config: dict):
    """Duração mínima e máxima da viagem, em dias.

    Aceita "duracao_min_dias"/"duracao_max_dias" ou, para manter o config
    antigo funcionando, usa o menor e o maior valor de "duracoes_dias".
    """
    duracoes = config.get("duracoes_dias", [7, 10])
    minimo = config.get("duracao_min_dias", min(duracoes))
    maximo = config.get("duracao_max_dias", max(duracoes))
    return minimo, maximo


# ---------------------------------------------------------------- busca ---

class ErroAPI(Exception):
    pass


def chamar_api(params: dict) -> list:
    """Uma chamada ao prices_for_dates, com nova tentativa em caso de limite (429)."""
    headers = {"X-Access-Token": TRAVELPAYOUTS_TOKEN, "Accept-Encoding": "gzip"}
    for tentativa in range(3):
        try:
            resp = requests.get(API_URL, params=params, headers=headers, timeout=30)
        except requests.RequestException as e:
            raise ErroAPI(f"falha de rede: {type(e).__name__}") from e

        if resp.status_code == 429:
            espera = 20 * (tentativa + 1)
            log(f"  [LIMITE] A API pediu para esperar; pausando {espera}s...")
            time.sleep(espera)
            continue
        if resp.status_code in (401, 403):
            raise ErroAPI(f"HTTP {resp.status_code}: token inválido ou sem acesso à API de dados")
        if resp.status_code != 200:
            raise ErroAPI(f"HTTP {resp.status_code}: {resp.text[:150]}")

        corpo = resp.json()
        if not corpo.get("success", False):
            raise ErroAPI(f"resposta sem sucesso: {str(corpo.get('error') or corpo)[:150]}")
        return corpo.get("data") or []
    raise ErroAPI("limite de requisições excedido repetidamente")


def link_aviasales(item: dict) -> str:
    link = item.get("link") or ""
    if not link:
        return "https://www.aviasales.com"
    if link.startswith("/"):
        return "https://www.aviasales.com" + link
    return "https://www.aviasales.com/search/" + link


def link_google_voos(origem: str, destino: str, ida: str, volta: str) -> str:
    texto = f"Flights to {destino} from {origem} on {ida} through {volta}"
    return "https://www.google.com/travel/flights?q=" + quote(texto)


def buscar_rota(rota: dict, meses: list, inicio: date, limite: date,
                dur_min: int, dur_max: int, mercado: str, pausa: float):
    """Todas as viagens de ida e volta da rota dentro da janela, filtradas.

    Para cada mês de ida faz duas chamadas: volta no mesmo mês e volta no mês
    seguinte (viagens que atravessam a virada do mês).
    """
    max_paradas = rota.get("max_paradas", 1)
    viagens = {}

    for mes_ida in meses:
        for mes_volta in (mes_ida, mes_seguinte(mes_ida)):
            params = {
                "origin": rota["origem"],
                "destination": rota["destino"],
                "departure_at": mes_ida,
                "return_at": mes_volta,
                "one_way": "false",
                "direct": "true" if max_paradas == 0 else "false",
                "currency": "brl",
                "sorting": "price",
                "limit": 1000,
            }
            if mercado:
                params["market"] = mercado

            for item in chamar_api(params):
                try:
                    ida = date.fromisoformat(str(item["departure_at"])[:10])
                    volta = date.fromisoformat(str(item["return_at"])[:10])
                    preco = float(item["price"])
                except (KeyError, TypeError, ValueError):
                    continue

                paradas = max(item.get("transfers") or 0, item.get("return_transfers") or 0)
                duracao = (volta - ida).days
                if not (inicio <= ida <= limite) or not (dur_min <= duracao <= dur_max):
                    continue
                if paradas > max_paradas or preco <= 0:
                    continue

                chave = (ida.isoformat(), volta.isoformat())
                if chave not in viagens or preco < viagens[chave]["preco"]:
                    viagens[chave] = {
                        "ida": chave[0],
                        "volta": chave[1],
                        "duracao": duracao,
                        "preco": preco,
                        "cia": item.get("airline") or "?",
                        "paradas": paradas,
                        "link": link_aviasales(item),
                    }
            time.sleep(pausa)

    return sorted(viagens.values(), key=lambda v: v["preco"])


def montar_mensagem(rota: dict, achados: list) -> str:
    e = html.escape
    linhas = [
        "✈️ <b>TARIFA BAIXA ENCONTRADA!</b>",
        f"🌍 <b>Destino:</b> {e(rota['nome'])} ({rota['origem']} ⇄ {rota['destino']})",
        f"🎯 <b>Teto:</b> R$ {rota['preco_maximo_brl']:,.2f}\n",
    ]
    for item in achados:
        google = link_google_voos(rota["origem"], rota["destino"], item["ida"], item["volta"])
        linhas.append(
            f"🗓️ <b>{item['ida']} a {item['volta']}</b> ({item['duracao']} dias)\n"
            f"💰 <b>R$ {item['preco']:,.2f}</b> | 🏢 {e(item['cia'])} ({item['paradas']} par.)\n"
            f"🔗 <a href=\"{e(item['link'])}\">Aviasales</a> · "
            f"<a href=\"{e(google)}\">Google Voos</a>\n"
        )
    linhas.append("<i>Preços vistos nas últimas 48h; confira antes de comprar.</i>")
    return "\n".join(linhas)


# ----------------------------------------------------------------- main ---

def main() -> int:
    if not TRAVELPAYOUTS_TOKEN:
        log("ERRO: TRAVELPAYOUTS_TOKEN não configurado (secret no GitHub ou arquivo .env).")
        return 1

    inicio_exec = time.monotonic()
    prazo = inicio_exec + MAX_RUNTIME_MIN * 60

    with open("config.json", "r", encoding="utf-8") as f:
        config = json.load(f)

    inicio, limite, meses = janela_de_busca(config)
    dur_min, dur_max = faixa_de_duracao(config)
    mercado = config.get("mercado", "br")
    pausa = float(config.get("pausa_entre_chamadas_s", 1.0))

    rotas = list(config["rotas"])
    random.shuffle(rotas)

    conn = abrir_db()
    log(f"Iniciando varredura: {len(rotas)} rotas x {len(meses)} meses "
        f"(ida entre {inicio} e {limite}, viagens de {dur_min} a {dur_max} dias).")

    falhas_seguidas = total_alertas = achados_total = 0
    abortado = None

    for idx, rota in enumerate(rotas, 1):
        if time.monotonic() > prazo:
            log("[TEMPO] Limite de execução atingido; encerrando com o que já foi visto.")
            break
        log(f"[{idx}/{len(rotas)}] {rota['nome']} ({rota['origem']}->{rota['destino']}) "
            f"| Teto: R$ {rota['preco_maximo_brl']}")

        try:
            viagens = buscar_rota(rota, meses, inicio, limite, dur_min, dur_max, mercado, pausa)
            falhas_seguidas = 0
        except ErroAPI as e:
            falhas_seguidas += 1
            log(f"  [AVISO] {e}")
            if "token" in str(e) or falhas_seguidas >= MAX_FALHAS_SEGUIDAS:
                abortado = str(e)
                break
            time.sleep(10 * falhas_seguidas)
            continue

        baratas = [v for v in viagens if v["preco"] <= rota["preco_maximo_brl"]]
        menor = f"R$ {viagens[0]['preco']:,.2f}" if viagens else "sem dados"
        log(f"  {len(viagens)} viagens na janela | mais barata: {menor} | abaixo do teto: {len(baratas)}")
        achados_total += len(baratas)

        novas = []
        for v in baratas:
            rota_id = f"{rota['origem']}-{rota['destino']}_{v['ida']}_{v['volta']}"
            if deve_notificar(conn, rota_id, v["preco"]):
                novas.append({**v, "rota_id": rota_id})

        if novas:
            top = novas[:5]
            if enviar_telegram(montar_mensagem(rota, top)):
                # Só grava depois do envio dar certo; se falhar, tenta na próxima execução.
                for item in top:
                    registrar_alerta(conn, item["rota_id"], item["preco"])
                total_alertas += 1
                log(f"  -> Alerta enviado no Telegram ({len(top)} datas).")

    conn.close()
    minutos = (time.monotonic() - inicio_exec) / 60
    log(f"Varredura concluída em {minutos:.1f} min | abaixo do teto: {achados_total} "
        f"| alertas enviados: {total_alertas}")

    if abortado:
        enviar_telegram("⚠️ <b>Flight Hunter</b>: varredura interrompida por erro na API "
                        f"Travelpayouts ({html.escape(abortado)}). Confira o log do GitHub Actions.")
        return 1  # Deixa o job vermelho no Actions.
    return 0


if __name__ == "__main__":
    sys.exit(main())