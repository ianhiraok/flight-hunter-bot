"""Diagnóstico 2: voos domésticos têm dados na Travelpayouts? (poucas chamadas, sem Telegram)

Uso (na pasta do projeto):  python diagnostico.py
"""
import time

import bot

MES_IDA = "2027-02"
testes = [
    # (origem, destino, só ida?)
    ("SAO", "FLN", False), ("SAO", "SSA", False), ("SAO", "REC", False),  # domésticos saindo de SP
    ("CGR", "SAO", True), ("SAO", "CGR", True),                          # Campo Grande, só ida
    ("CGR", None, True),                                                 # qualquer destino saindo de CGR
]

for origem, destino, so_ida in testes:
    params = {"origin": origem, "departure_at": MES_IDA, "currency": "brl",
              "market": "br", "sorting": "price", "limit": 1000,
              "one_way": "true" if so_ida else "false"}
    if destino:
        params["destination"] = destino
    if not so_ida:
        params["return_at"] = bot.mes_seguinte(MES_IDA)
    rotulo = f"{origem}->{destino or 'qualquer'} ({'só ida' if so_ida else 'ida e volta'})"
    try:
        itens = bot.chamar_api(params)
    except bot.ErroAPI as e:
        print(f"{rotulo}: FALHOU -> {e}")
        continue
    precos = [i for i in itens if isinstance(i.get("price"), (int, float))]
    if precos:
        b = min(precos, key=lambda i: i["price"])
        destinos = sorted({i.get("destination") for i in precos})[:8]
        print(f"{rotulo}: {len(precos)} preços | mais barato R$ {b['price']:,.0f} "
              f"({str(b.get('departure_at'))[:10]}, ->{b.get('destination')}) | destinos: {destinos}")
    else:
        print(f"{rotulo}: nenhum preço")
    time.sleep(1)