import json
import os
import random
import re
import sqlite3
import time
from datetime import datetime, timedelta
import requests
from dotenv import load_dotenv
from fast_flights import FlightQuery, Passengers, create_query, get_flights

load_dotenv()

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")
DB_PATH = "historico_voos.db"


def init_db():
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS alertas_enviados (
            rota_id TEXT PRIMARY KEY,
            menor_preco REAL,
            atualizado_em TEXT
        )
    """)
    conn.commit()
    conn.close()


def parse_preco(preco_str: str) -> float:
    if not preco_str:
        return float("inf")
    numeros = re.sub(r"[^\d]", "", preco_str)
    return float(numeros) if numeros else float("inf")


def deve_notificar(rota_id: str, preco_atual: float) -> bool:
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute("SELECT menor_preco FROM alertas_enviados WHERE rota_id = ?", (rota_id,))
    row = cursor.fetchone()

    if row is None or preco_atual <= (row[0] - 30):
        cursor.execute("""
            INSERT INTO alertas_enviados (rota_id, menor_preco, atualizado_em)
            VALUES (?, ?, ?)
            ON CONFLICT(rota_id) DO UPDATE SET
                menor_preco = excluded.menor_preco,
                atualizado_em = excluded.atualizado_em
        """, (rota_id, preco_atual, datetime.now().isoformat()))
        conn.commit()
        conn.close()
        return True

    conn.close()
    return False


def enviar_telegram(mensagem: str):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": mensagem,
        "parse_mode": "Markdown",
        "disable_web_page_preview": True
    }
    resp = requests.post(url, json=payload, timeout=15)
    resp.raise_for_status()


def gerar_combinacoes_datas(meses: int, antecedencia_min: int, passo: int, duracoes: list):
    hoje = datetime.now().date()
    data_inicio = hoje + timedelta(days=antecedencia_min)
    data_limite = hoje + timedelta(days=meses * 30)

    combinacoes = []
    data_ida_atual = data_inicio

    while data_ida_atual <= data_limite:
        for duracao in duracoes:
            data_volta = data_ida_atual + timedelta(days=duracao)
            combinacoes.append((
                data_ida_atual.strftime("%Y-%m-%d"),
                data_volta.strftime("%Y-%m-%d"),
                duracao
            ))
        data_ida_atual += timedelta(days=passo)

    return combinacoes


def consultar_voo(rota: dict, data_ida: str, data_volta: str):
    query = create_query(
        flights=[
            FlightQuery(
                date=data_ida,
                from_airport=rota["origem"],
                to_airport=rota["destino"],
                max_stops=rota.get("max_paradas", 1)
            ),
            FlightQuery(
                date=data_volta,
                from_airport=rota["destino"],
                to_airport=rota["origem"],
                max_stops=rota.get("max_paradas", 1)
            )
        ],
        trip="round-trip",
        seat="economy",
        passengers=Passengers(adults=1),
        currency="BRL"
    )

    resultado = get_flights(query)
    if not resultado or not resultado.flights:
        return None

    melhor_voo = min(resultado.flights, key=lambda f: parse_preco(f.price))
    return {
        "preco": parse_preco(melhor_voo.price),
        "cia": melhor_voo.name,
        "paradas": melhor_voo.stops
    }


def main():
    init_db()
    with open("config.json", "r", encoding="utf-8") as f:
        config = json.load(f)

    combinacoes = gerar_combinacoes_datas(
        meses=config.get("janela_meses", 4),
        antecedencia_min=config.get("dias_antecedencia_minima", 15),
        passo=config.get("passo_dias_busca", 8),
        duracoes=config.get("duracoes_dias", [7, 10])
    )

    rotas = config["rotas"]
    random.shuffle(rotas)

    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] Iniciando varredura: {len(rotas)} destinos x {len(combinacoes)} janelas.")
    erros_seguidos = 0
    total_alertas = 0

    for idx, rota in enumerate(rotas, 1):
        print(f"\n[{idx}/{len(rotas)}] {rota['nome']} ({rota['origem']}->{rota['destino']}) | Teto: R$ {rota['preco_maximo_brl']}")
        achados_rota = []

        for data_ida, data_volta, duracao in combinacoes:
            try:
                voo = consultar_voo(rota, data_ida, data_volta)
                erros_seguidos = 0

                if voo and voo["preco"] < float("inf"):
                    if voo["preco"] <= rota["preco_maximo_brl"]:
                        print(f"  [ACHADO!] {data_ida} a {data_volta} ({duracao}d): R$ {voo['preco']:,.2f} ({voo['cia']})")
                        rota_id = f"{rota['origem']}-{rota['destino']}_{data_ida}_{data_volta}"
                        if deve_notificar(rota_id, voo["preco"]):
                            achados_rota.append({
                                "ida": data_ida,
                                "volta": data_volta,
                                "duracao": duracao,
                                "preco": voo["preco"],
                                "cia": voo["cia"],
                                "paradas": voo["paradas"]
                            })
            except Exception as e:
                erros_seguidos += 1
                print(f"  [AVISO] Falha em {data_ida}->{data_volta}: {e}")
                if erros_seguidos >= 3:
                    print("  [BACKOFF] 3 erros seguidos. Pausando 60s...")
                    time.sleep(60)
                    erros_seguidos = 0

            # Delay equilibrado para runner de nuvem
            time.sleep(random.uniform(5.0, 9.0))

        if achados_rota:
            achados_rota.sort(key=lambda x: x["preco"])
            top_achados = achados_rota[:5]

            linhas = [
                f"✈️ *TARIFA BAIXA ENCONTRADA!*",
                f"🌍 *Destino:* {rota['nome']} ({rota['origem']} ⇄ {rota['destino']})",
                f"🎯 *Teto:* R$ {rota['preco_maximo_brl']:,.2f}\n"
            ]

            for item in top_achados:
                link_google = (
                    f"https://www.google.com/travel/flights?q=Flights%20to%20{rota['destino']}"
                    f"%20from%20{rota['origem']}%20on%20{item['ida']}%20through%20{item['volta']}"
                )
                linhas.append(
                    f"🗓️ *{item['ida']} a {item['volta']}* ({item['duracao']} dias)\n"
                    f"💰 *R$ {item['preco']:,.2f}* | 🏢 {item['cia']} ({item['paradas']} par.)\n"
                    f"🔗 [Ver no Google Voos]({link_google})\n"
                )

            enviar_telegram("\n".join(linhas))
            total_alertas += 1
            print(f" -> Alerta enviado no Telegram para {rota['nome']}!")

    print(f"\n[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] Varredura concluída! Alertas enviados: {total_alertas}")


if __name__ == "__main__":
    main()