import html
import json
import os
import random
import sqlite3
import statistics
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
MAX_RUNTIME_MIN = float(os.getenv("MAX_RUNTIME_MIN", "40"))

# Falhas seguidas da API antes de desistir da execução.
MAX_FALHAS_SEGUIDAS = int(os.getenv("MAX_FALHAS_SEGUIDAS", "8"))

# Queda mínima (R$) em relação ao último alerta da mesma viagem para avisar de novo.
QUEDA_MINIMA_REALERTA = 30

# Quantas opções mostrar por seção (perfil x tipo de bilhete) em cada alerta.
MAX_ITENS_POR_SECAO = 3

# Códigos de cidade e os aeroportos que eles cobrem (para não usar um hub
# que já é o próprio destino, como PAR para Paris).
AEROPORTOS_DA_CIDADE = {
    "PAR": {"CDG", "ORY", "BVA"}, "LON": {"LHR", "LGW", "STN", "LTN", "LCY"},
    "MIL": {"MXP", "LIN", "BGY"}, "ROM": {"FCO", "CIA"}, "SAO": {"GRU", "CGH", "VCP"},
}


def log(msg: str):
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def mesma_cidade(a: str, b: str) -> bool:
    return a == b or b in AEROPORTOS_DA_CIDADE.get(a, ()) or a in AEROPORTOS_DA_CIDADE.get(b, ())


# ---------------------------------------------------------------- banco ---

def abrir_db(historico_dias: int) -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS alertas_enviados (
            rota_id TEXT PRIMARY KEY,
            menor_preco REAL,
            atualizado_em TEXT
        )
    """)
    # Preços vistos (bilhete único), base do teto automático.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS precos_vistos (
            rota TEXT, perfil TEXT, data_coleta TEXT, ida TEXT, volta TEXT, preco REAL,
            PRIMARY KEY (rota, perfil, data_coleta, ida, volta)
        )
    """)
    hoje = date.today()
    # rota_id = "ORIG-DEST_AAAA-MM-DD_..." : apaga alertas de viagens cuja ida já passou.
    conn.execute("DELETE FROM alertas_enviados WHERE substr(rota_id, 9, 10) < ?", (hoje.isoformat(),))
    corte = (hoje - timedelta(days=historico_dias)).isoformat()
    conn.execute("DELETE FROM precos_vistos WHERE data_coleta < ?", (corte,))
    conn.commit()
    return conn


def deve_notificar(conn, rota_id: str, preco: float) -> bool:
    row = conn.execute(
        "SELECT menor_preco FROM alertas_enviados WHERE rota_id = ?", (rota_id,)
    ).fetchone()
    return row is None or preco <= row[0] - QUEDA_MINIMA_REALERTA


def registrar_alerta(conn, rota_id: str, preco: float):
    conn.execute("""
        INSERT INTO alertas_enviados (rota_id, menor_preco, atualizado_em)
        VALUES (?, ?, ?)
        ON CONFLICT(rota_id) DO UPDATE SET
            menor_preco = excluded.menor_preco,
            atualizado_em = excluded.atualizado_em
    """, (rota_id, preco, datetime.now().isoformat()))
    conn.commit()


def registrar_precos(conn, rota: str, perfil: str, viagens: list):
    hoje = date.today().isoformat()
    conn.executemany(
        "INSERT OR REPLACE INTO precos_vistos VALUES (?, ?, ?, ?, ?, ?)",
        # Do mais caro para o mais barato: na mesma data fica gravado o menor preço.
        [(rota, perfil, hoje, v["ida"], v["volta"], v["preco"])
         for v in sorted(viagens, key=lambda v: v["preco"], reverse=True)],
    )
    conn.commit()


def desconto_da_regiao(cfg_teto: dict, regiao) -> float:
    return cfg_teto.get("desconto_pct_por_regiao", {}).get(regiao, cfg_teto.get("desconto_pct", 20))


def limite_de_alerta(conn, rota: str, perfil: str, regiao, teto_reserva: float, cfg_teto: dict):
    """Preço máximo para alertar.

    Com histórico suficiente: a mediana dos preços vistos nos últimos dias,
    menos o desconto da região (ex.: 25% abaixo do normal para rotas nacionais).
    Sem histórico (rota nova ou com poucos dados): usa o teto de reserva do config.
    Retorna (limite, descrição, mediana ou None).
    """
    precos = [r[0] for r in conn.execute(
        "SELECT preco FROM precos_vistos WHERE rota = ? AND perfil = ?", (rota, perfil))]
    if len(precos) >= cfg_teto.get("min_amostras", 10):
        mediana = statistics.median(precos)
        desconto = desconto_da_regiao(cfg_teto, regiao)
        return (mediana * (1 - desconto / 100),
                f"{desconto:g}% abaixo do normal de R$ {mediana:,.0f}", mediana)
    return teto_reserva, f"teto de reserva, aprendendo ({len(precos)} preços vistos)", None


def classificar_oferta(preco: float, mediana, cfg_teto: dict):
    """Nível da oferta: 🔥 boa oferta ou 🔥🔥🔥 imperdível (bem abaixo do normal).

    Retorna (selo, porcentagem abaixo da mediana ou None).
    """
    if not mediana:
        return "🔥", None
    abaixo = (1 - preco / mediana) * 100
    if abaixo >= cfg_teto.get("imperdivel_pct", 30):
        return "🔥🔥🔥 IMPERDÍVEL", abaixo
    return "🔥", abaixo


# ------------------------------------------------------------- telegram ---

def enviar_telegram(mensagem: str) -> bool:
    """Envia a mensagem. Nunca derruba a varredura: retorna False se falhar."""
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        log("  [TELEGRAM] Token/chat não configurados; mensagem só no log:\n" + mensagem)
        return False

    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = {"chat_id": TELEGRAM_CHAT_ID, "text": mensagem,
               "parse_mode": "HTML", "disable_web_page_preview": True}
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


def perfis_do_config(config: dict) -> list:
    """Perfis de duração. Mantém compatível com o config antigo (duracao_min/max_dias)."""
    if config.get("perfis"):
        return config["perfis"]
    duracoes = config.get("duracoes_dias", [7, 10])
    return [{"nome": "Férias",
             "dias_min": config.get("duracao_min_dias", min(duracoes)),
             "dias_max": config.get("duracao_max_dias", max(duracoes)),
             "regioes": None}]


def perfis_da_rota(perfis: list, rota: dict) -> list:
    regiao = rota.get("regiao")
    return [p for p in perfis if not p.get("regioes") or regiao in p["regioes"]]


# ------------------------------------------------------------------ API ---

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


def _data_hora(valor):
    try:
        return datetime.fromisoformat(str(valor).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


class Buscador:
    """Faz as chamadas à API e guarda o resultado durante a execução.

    Um mesmo par (ex.: SAO ⇄ LIS) é usado tanto como rota própria quanto como
    primeiro trecho de combinações via hub; com o cache ele é buscado uma vez só.
    """

    def __init__(self, meses: list, mercado: str, pausa: float):
        self.meses = meses
        self.mercado = mercado
        self.pausa = pausa
        self._cache = {}
        self.chamadas = 0
        self.mostrar_progresso = False  # o teste_local liga para mostrar cada consulta

    def ida_e_volta(self, origem: str, destino: str, max_paradas: int, mercado=None) -> list:
        mercado = self.mercado if mercado is None else mercado
        chave = (origem, destino, max_paradas == 0, mercado)
        if chave in self._cache:
            return self._cache[chave]

        viagens = {}
        for mes_ida in self.meses:
            # Volta no mesmo mês e no seguinte (viagens que atravessam a virada do mês).
            for mes_volta in (mes_ida, mes_seguinte(mes_ida)):
                params = {
                    "origin": origem, "destination": destino,
                    "departure_at": mes_ida, "return_at": mes_volta,
                    "one_way": "false", "direct": "true" if max_paradas == 0 else "false",
                    "currency": "brl", "sorting": "price", "limit": 1000,
                }
                if mercado:
                    params["market"] = mercado
                itens = chamar_api(params)
                self._contar(f"ida e volta {origem}⇄{destino} ({mes_ida}/{mes_volta})", itens)
                for item in itens:
                    v = self._normalizar(item)
                    if v is None or v["paradas"] > max_paradas:
                        continue
                    k = (v["ida_dt"], v["volta_dt"])
                    if k not in viagens or v["preco"] < viagens[k]["preco"]:
                        viagens[k] = v
                time.sleep(self.pausa)

        resultado = sorted(viagens.values(), key=lambda v: v["preco"])
        self._cache[chave] = resultado
        return resultado

    def so_ida(self, origem: str, destino: str, max_paradas: int, mercado=None) -> list:
        """Passagens só de ida (como as low-cost na Europa costumam ser vendidas)."""
        mercado = self.mercado if mercado is None else mercado
        chave = ("so_ida", origem, destino, max_paradas == 0, mercado)
        if chave in self._cache:
            return self._cache[chave]

        voos = {}
        for mes in self.meses + [mes_seguinte(self.meses[-1])]:  # +1 mês para a volta
            params = {
                "origin": origem, "destination": destino, "departure_at": mes,
                "one_way": "true", "direct": "true" if max_paradas == 0 else "false",
                "currency": "brl", "sorting": "price", "limit": 1000,
            }
            if mercado:
                params["market"] = mercado
            itens = chamar_api(params)
            self._contar(f"só ida {origem}→{destino} ({mes})", itens)
            for item in itens:
                ida_dt = _data_hora(item.get("departure_at"))
                try:
                    preco = float(item["price"])
                except (KeyError, TypeError, ValueError):
                    continue
                paradas = item.get("transfers") or 0
                if ida_dt is None or preco <= 0 or paradas > max_paradas:
                    continue
                if ida_dt not in voos or preco < voos[ida_dt]["preco"]:
                    voos[ida_dt] = {
                        "ida_dt": ida_dt, "ida": ida_dt.date().isoformat(), "preco": preco,
                        "cia": item.get("airline") or "?", "paradas": paradas,
                        "min_ida": item.get("duration_to") or item.get("duration"),
                        "link": link_aviasales(item),
                    }
            time.sleep(self.pausa)

        resultado = sorted(voos.values(), key=lambda v: v["ida_dt"])
        self._cache[chave] = resultado
        return resultado

    def _contar(self, descricao: str, itens: list):
        self.chamadas += 1
        if self.mostrar_progresso:
            print(f"  [{self.chamadas:3d}] {descricao}: {len(itens)} preços", flush=True)

    @staticmethod
    def _normalizar(item: dict):
        ida_dt = _data_hora(item.get("departure_at"))
        volta_dt = _data_hora(item.get("return_at"))
        try:
            preco = float(item["price"])
        except (KeyError, TypeError, ValueError):
            return None
        if ida_dt is None or volta_dt is None or preco <= 0:
            return None
        return {
            "ida_dt": ida_dt, "volta_dt": volta_dt,
            "ida": ida_dt.date().isoformat(), "volta": volta_dt.date().isoformat(),
            "preco": preco,
            "cia": item.get("airline") or "?",
            "paradas": max(item.get("transfers") or 0, item.get("return_transfers") or 0),
            "min_ida": item.get("duration_to"),      # duração do trecho de ida, em minutos
            "min_volta": item.get("duration_back"),  # duração do trecho de volta, em minutos
            "link": link_aviasales(item),
        }


def filtrar_perfil(viagens: list, perfil: dict, inicio: date, limite: date) -> list:
    saida = []
    for v in viagens:
        ida, volta = date.fromisoformat(v["ida"]), date.fromisoformat(v["volta"])
        duracao = (volta - ida).days
        if inicio <= ida <= limite and perfil["dias_min"] <= duracao <= perfil["dias_max"]:
            saida.append({**v, "duracao": duracao})
    return saida


# --------------------------------------------------- bilhetes separados ---
#
# Toda combinação vira um dicionário com:
#   tipo, via, ida, volta (datas da viagem toda), preco (soma), paradas, cia,
#   trechos: lista de {"rotulo", "data", "preco", "cia", "link"} (um por bilhete)

TITULOS = {
    "unico": "bilhete único",
    "hub": "com escala em outra cidade (bilhetes separados)",
    "posicionamento": "saindo de outra cidade (bilhetes separados)",
    "open_jaw": "chegando por uma cidade e voltando por outra",
}


def _chegada(partida: datetime, minutos):
    if partida is None or not isinstance(minutos, (int, float)) or minutos <= 0:
        return None
    return partida + timedelta(minutes=minutos)


def _conexao_ok(chegada, partida, min_h: float, max_h: float, data_chegada: date, data_partida: date) -> bool:
    """Tempo entre chegar numa cidade e embarcar no próximo bilhete.

    Com horário e duração do voo, confere as horas exatas. Sem a duração
    (nem sempre vem da API), exige ao menos um dia inteiro de folga.
    """
    if chegada is not None:
        horas = (partida - chegada).total_seconds() / 3600
        return min_h <= horas <= max_h
    dias = (data_partida - data_chegada).days
    return 1 <= dias <= max(1, int(max_h // 24) + 1)


def _trecho_ida_volta(rotulo: str, v: dict) -> dict:
    return {"rotulo": rotulo, "data": f"{v['ida']} e {v['volta']}", "preco": v["preco"],
            "cia": v["cia"], "link": v["link"]}


def _trecho_so_ida(rotulo: str, v: dict) -> dict:
    return {"rotulo": rotulo, "data": v["ida"], "preco": v["preco"], "cia": v["cia"], "link": v["link"]}


def _guardar_melhor(melhores: dict, combinacao: dict):
    chave = (combinacao["ida"], combinacao["volta"])
    if chave not in melhores or combinacao["preco"] < melhores[chave]["preco"]:
        melhores[chave] = combinacao


def combinar_via_hub(origem, destino, hub, trecho1, ida_hub_destino, volta_destino_hub, cfg) -> list:
    """Escala em outra cidade, 3 bilhetes:
      1) ida e volta origem ⇄ hub (voo longo)
      2) só ida hub → destino (depois de chegar no hub)
      3) só ida destino → hub (antes do voo de volta)
    """
    min_h, max_h = cfg.get("conexao_min_horas", 4), cfg.get("conexao_max_horas", 36)
    melhores = {}
    for a in trecho1:
        chegada_hub = _chegada(a["ida_dt"], a["min_ida"])
        idas = [b for b in ida_hub_destino
                if _conexao_ok(chegada_hub, b["ida_dt"], min_h, max_h, a["ida_dt"].date(), b["ida_dt"].date())]
        voltas = [c for c in volta_destino_hub
                  if _conexao_ok(_chegada(c["ida_dt"], c["min_ida"]), a["volta_dt"], min_h, max_h,
                                 c["ida_dt"].date(), a["volta_dt"].date())]
        if not idas or not voltas:
            continue
        b = min(idas, key=lambda v: v["preco"])
        voltas = [c for c in voltas if c["ida_dt"] > b["ida_dt"]]
        if not voltas:
            continue
        c = min(voltas, key=lambda v: v["preco"])
        _guardar_melhor(melhores, {
            "tipo": "hub", "via": hub, "ida": a["ida"], "volta": a["volta"],
            "preco": a["preco"] + b["preco"] + c["preco"], "paradas": a["paradas"] + 1,
            "trechos": [_trecho_ida_volta(f"{origem}⇄{hub}", a),
                        _trecho_so_ida(f"{hub}→{destino}", b),
                        _trecho_so_ida(f"{destino}→{hub}", c)],
        })
    return sorted(melhores.values(), key=lambda v: v["preco"])


def combinar_posicionamento(origem, destino, cidade, ida_origem_cidade, longo, volta_cidade_origem, cfg) -> list:
    """Saindo de outra cidade, 3 bilhetes:
      1) só ida origem → cidade (voo curto de posicionamento)
      2) ida e volta cidade ⇄ destino (voo longo)
      3) só ida cidade → origem (depois de voltar do destino)
    """
    min_h, max_h = cfg.get("conexao_min_horas", 4), cfg.get("conexao_max_horas", 36)
    melhores = {}
    for r in longo:
        idas = [a for a in ida_origem_cidade
                if _conexao_ok(_chegada(a["ida_dt"], a["min_ida"]), r["ida_dt"], min_h, max_h,
                               a["ida_dt"].date(), r["ida_dt"].date())]
        chegada_volta = _chegada(r["volta_dt"], r["min_volta"])
        voltas = [c for c in volta_cidade_origem
                  if _conexao_ok(chegada_volta, c["ida_dt"], min_h, max_h, r["volta_dt"].date(), c["ida_dt"].date())]
        if not idas or not voltas:
            continue
        a = min(idas, key=lambda v: v["preco"])
        c = min(voltas, key=lambda v: v["preco"])
        _guardar_melhor(melhores, {
            "tipo": "posicionamento", "via": cidade, "ida": a["ida"], "volta": c["ida"],
            "preco": a["preco"] + r["preco"] + c["preco"], "paradas": r["paradas"] + 1,
            "trechos": [_trecho_so_ida(f"{origem}→{cidade}", a),
                        _trecho_ida_volta(f"{cidade}⇄{destino}", r),
                        _trecho_so_ida(f"{cidade}→{origem}", c)],
        })
    return sorted(melhores.values(), key=lambda v: v["preco"])


def combinar_open_jaw(origem, destino, outra, ida_origem_destino, volta_outra_origem, dias_max: int) -> list:
    """Chega por uma cidade e volta por outra, 2 bilhetes só de ida:
      1) origem → destino
      2) outra cidade → origem
    O deslocamento entre as duas cidades (trem, ônibus ou voo) fica por sua conta.
    """
    melhores = {}
    for a in ida_origem_destino:
        for c in volta_outra_origem:
            dias = (c["ida_dt"].date() - a["ida_dt"].date()).days
            if dias < 2 or dias > dias_max:
                continue
            _guardar_melhor(melhores, {
                "tipo": "open_jaw", "via": outra, "ida": a["ida"], "volta": c["ida"],
                "preco": a["preco"] + c["preco"], "paradas": max(a["paradas"], c["paradas"]),
                "trechos": [_trecho_so_ida(f"{origem}→{destino}", a),
                            _trecho_so_ida(f"{outra}→{origem}", c)],
            })
    return sorted(melhores.values(), key=lambda v: v["preco"])


def gerar_combinacoes(buscador, rota: dict, rotas: list, estrategias: dict, dias_max: int) -> list:
    """Roda as estratégias que valem para a região da rota e junta os resultados."""
    origem, destino, regiao = rota["origem"], rota["destino"], rota.get("regiao")
    paradas_longo = rota.get("max_paradas", 1)
    resultado = []

    hub_cfg = estrategias.get("escala_em_hub", {})
    if hub_cfg.get("ativo", True) and regiao in hub_cfg:
        regra = hub_cfg[regiao]
        for hub in regra.get("hubs", []):
            if mesma_cidade(hub, destino) or mesma_cidade(hub, origem):
                continue
            t1 = buscador.ida_e_volta(origem, hub, paradas_longo)
            if not t1:
                continue
            curto = regra.get("max_paradas_trecho_curto", 0)
            t2 = buscador.so_ida(hub, destino, curto, mercado="")
            t3 = buscador.so_ida(destino, hub, curto, mercado="") if t2 else []
            resultado += combinar_via_hub(origem, destino, hub, t1, t2, t3, estrategias)

    pos_cfg = estrategias.get("saindo_de_outra_cidade", {})
    if pos_cfg.get("ativo", True) and regiao in pos_cfg.get("regioes", []):
        paradas_pos = pos_cfg.get("max_paradas_posicionamento", 0)
        for cidade in pos_cfg.get("cidades", []):
            if mesma_cidade(cidade, origem) or mesma_cidade(cidade, destino):
                continue
            longo = buscador.ida_e_volta(cidade, destino, paradas_longo)
            if not longo:
                continue
            ida = buscador.so_ida(origem, cidade, paradas_pos)
            volta = buscador.so_ida(cidade, origem, paradas_pos) if ida else []
            resultado += combinar_posicionamento(origem, destino, cidade, ida, longo, volta, estrategias)

    oj_cfg = estrategias.get("chegar_e_voltar_por_cidades_diferentes", {})
    if oj_cfg.get("ativo", True) and regiao in oj_cfg.get("regioes", []):
        ida = buscador.so_ida(origem, destino, paradas_longo)
        if ida:
            for outra in rotas:
                if outra.get("regiao") != regiao or outra["destino"] == destino \
                        or outra["origem"] != origem:
                    continue
                volta = buscador.so_ida(outra["destino"], origem, outra.get("max_paradas", 1))
                resultado += combinar_open_jaw(origem, destino, outra["destino"], ida, volta, dias_max)

    return resultado


def menor_unico_perto(diretas: list, ida: str, dias: int = 3):
    """Bilhete único mais barato saindo até `dias` antes/depois da data (mesmo perfil)."""
    alvo = date.fromisoformat(ida)
    precos = [v["preco"] for v in diretas
              if abs((date.fromisoformat(v["ida"]) - alvo).days) <= dias]
    return min(precos, default=None)


# ------------------------------------------------------------- mensagem ---

def formatar_opcao(rota: dict, it: dict) -> str:
    e = html.escape
    selo = it.get("selo", "🔥")
    abaixo = f" · {it['abaixo']:.0f}% abaixo do normal" if it.get("abaixo") else ""
    cab = (f"{selo} 🗓️ <b>{it['ida']} a {it['volta']}</b> ({it['duracao']} dias) · "
           f"💰 <b>R$ {it['preco']:,.2f}</b>{abaixo}")
    if it["tipo"] == "unico":
        google = link_google_voos(rota["origem"], rota["destino"], it["ida"], it["volta"])
        return (f"{cab}\n🏢 {e(it['cia'])} ({it['paradas']} par.) · "
                f"<a href=\"{e(it['link'])}\">Aviasales</a> · <a href=\"{e(google)}\">Google Voos</a>")
    linhas = [f"{cab}\n🔀 {len(it['trechos'])} bilhetes:"]
    for t in it["trechos"]:
        linhas.append(f"  • <a href=\"{e(t['link'])}\">{e(t['rotulo'])}</a> {t['data']} "
                      f"R$ {t['preco']:,.0f} ({e(t['cia'])})")
    if it.get("economia"):
        linhas.append(f"💡 R$ {it['economia']:,.0f} a menos que o bilhete único mais barato em datas próximas")
    return "\n".join(linhas)


def montar_mensagens(rota: dict, secoes: list) -> list:
    """secoes: lista de (titulo, limite_desc, itens). Divide em várias mensagens se ficar longa."""
    e = html.escape
    imperdivel = any("IMPERDÍVEL" in it.get("selo", "") for _, _, itens in secoes for it in itens)
    titulo = "🔥🔥🔥 <b>OFERTA IMPERDÍVEL!</b>" if imperdivel else "✈️ <b>TARIFA BAIXA ENCONTRADA!</b>"
    cabecalho = (f"{titulo}\n"
                 f"🌍 <b>{e(rota['nome'])}</b> ({rota['origem']} ⇄ {rota['destino']})")
    rodape = []
    if any(it["tipo"] != "unico" for _, _, itens in secoes for it in itens):
        rodape.append("⚠️ <i>Bilhetes separados: se um voo atrasar, a cia do próximo não tem obrigação "
                      "de te reacomodar, e a bagagem precisa ser retirada e despachada de novo.</i>")
    rodape.append("<i>Preços vistos nas últimas 48h; confira antes de comprar.</i>")
    rodape = "\n" + "\n".join(rodape)

    mensagens, atual = [], cabecalho
    for titulo, limite_desc, itens in secoes:
        bloco = f"\n\n<b>{e(titulo)}</b> <i>({e(limite_desc)})</i>\n" + "\n".join(
            formatar_opcao(rota, it) for it in itens)
        if len(atual) + len(bloco) + len(rodape) > 3900 and atual != cabecalho:
            mensagens.append(atual + rodape)
            atual = cabecalho + " (continuação)"
        atual += bloco
    mensagens.append(atual + rodape)
    return mensagens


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
    perfis = perfis_do_config(config)
    cfg_teto = config.get("teto_automatico", {})
    estrategias = config.get("estrategias", {})
    buscador = Buscador(meses, config.get("mercado", "br"),
                        float(config.get("pausa_entre_chamadas_s", 1.0)))

    todas_rotas = list(config["rotas"])
    rotas = todas_rotas[:]
    random.shuffle(rotas)

    conn = abrir_db(cfg_teto.get("historico_dias", 30))
    log(f"Iniciando varredura: {len(rotas)} rotas, ida entre {inicio} e {limite}, perfis: "
        + ", ".join(f"{p['nome']} ({p['dias_min']}-{p['dias_max']}d)" for p in perfis))

    falhas_seguidas = total_alertas = 0
    abortado = None

    for idx, rota in enumerate(rotas, 1):
        if time.monotonic() > prazo:
            log("[TEMPO] Limite de execução atingido; encerrando com o que já foi visto.")
            break
        chave_rota = f"{rota['origem']}-{rota['destino']}"
        perfis_rota = perfis_da_rota(perfis, rota)
        dias_max = max((p["dias_max"] for p in perfis_rota), default=10)
        log(f"[{idx}/{len(rotas)}] {rota['nome']} ({chave_rota})")

        try:
            diretas = buscador.ida_e_volta(rota["origem"], rota["destino"], rota.get("max_paradas", 1))
            combinacoes = gerar_combinacoes(buscador, rota, todas_rotas, estrategias, dias_max)
            falhas_seguidas = 0
        except ErroAPI as e:
            falhas_seguidas += 1
            log(f"  [AVISO] {e}")
            if "token" in str(e) or falhas_seguidas >= MAX_FALHAS_SEGUIDAS:
                abortado = str(e)
                break
            time.sleep(10 * falhas_seguidas)
            continue

        secoes, para_registrar = [], []
        for perfil in perfis_rota:
            diretas_p = [{**v, "tipo": "unico", "via": ""} for v in filtrar_perfil(diretas, perfil, inicio, limite)]
            registrar_precos(conn, chave_rota, perfil["nome"], diretas_p)
            teto, teto_desc, mediana = limite_de_alerta(conn, chave_rota, perfil["nome"], rota.get("regiao"),
                                                        rota.get("preco_maximo_brl", 3500), cfg_teto)

            # Combinação só entra se for mais barata que o bilhete único em datas próximas.
            combinadas_p = []
            for c in filtrar_perfil(combinacoes, perfil, inicio, limite):
                ref = menor_unico_perto(diretas_p, c["ida"])
                if ref is not None and c["preco"] >= ref:
                    continue
                combinadas_p.append({**c, "economia": (ref - c["preco"]) if ref else None})

            todas = diretas_p + combinadas_p
            menor = min((v["preco"] for v in todas), default=None)
            por_tipo = {t: sum(1 for v in combinadas_p if v["tipo"] == t)
                        for t in ("hub", "posicionamento", "open_jaw")}
            log(f"  {perfil['nome']}: único {len(diretas_p)} | escala {por_tipo['hub']} | "
                f"outra cidade {por_tipo['posicionamento']} | 2 cidades {por_tipo['open_jaw']} | "
                f"mais barata: {'R$ %s' % format(menor, ',.0f') if menor else 'sem dados'} | "
                f"limite R$ {teto:,.0f} ({teto_desc})")

            for tipo in ("unico", "hub", "posicionamento", "open_jaw"):
                novos = []
                for v in sorted((x for x in todas if x["tipo"] == tipo), key=lambda x: x["preco"]):
                    if v["preco"] > teto:
                        break
                    rota_id = f"{chave_rota}_{v['ida']}_{v['volta']}_{tipo}{v.get('via', '')}"
                    if deve_notificar(conn, rota_id, v["preco"]):
                        selo, abaixo = classificar_oferta(v["preco"], mediana, cfg_teto)
                        novos.append({**v, "rota_id": rota_id, "selo": selo, "abaixo": abaixo})
                if novos:
                    # Mostra só as mais baratas, mas registra todas: assim as que ficaram
                    # de fora não chegam "a conta-gotas" nas próximas execuções.
                    secoes.append((f"{perfil['nome']} · {TITULOS[tipo]}", teto_desc,
                                   novos[:MAX_ITENS_POR_SECAO]))
                    para_registrar.extend(novos)

        if secoes:
            mensagens = montar_mensagens(rota, secoes)
            if all(enviar_telegram(m) for m in mensagens):
                # Só grava depois do envio dar certo; se falhar, tenta na próxima execução.
                for item in para_registrar:
                    registrar_alerta(conn, item["rota_id"], item["preco"])
                total_alertas += 1
                log(f"  -> Alerta enviado no Telegram ({len(para_registrar)} opções abaixo do limite).")

    conn.close()
    minutos = (time.monotonic() - inicio_exec) / 60
    log(f"Varredura concluída em {minutos:.1f} min | chamadas à API: {buscador.chamadas} "
        f"| alertas enviados: {total_alertas}")

    if abortado:
        enviar_telegram("⚠️ <b>Flight Hunter</b>: varredura interrompida por erro na API "
                        f"Travelpayouts ({html.escape(abortado)}). Confira o log do GitHub Actions.")
        return 1  # Deixa o job vermelho no Actions.
    return 0


if __name__ == "__main__":
    sys.exit(main())