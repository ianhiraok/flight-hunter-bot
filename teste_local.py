"""Teste rápido da API Travelpayouts (poucas chamadas, não envia Telegram).

Uso (na pasta do projeto, com TRAVELPAYOUTS_TOKEN no arquivo .env):
    python teste_local.py
"""
import json

import bot

with open("config.json", encoding="utf-8") as f:
    config = json.load(f)

inicio, limite, meses = bot.janela_de_busca(config)
dur_min, dur_max = bot.faixa_de_duracao(config)
print(f"Janela de ida: {inicio} a {limite} | meses: {meses} | duração: {dur_min}-{dur_max} dias\n")

testes = [
    {"nome": "CGR -> GRU", "origem": "CGR", "destino": "GRU", "max_paradas": 1},
    {"nome": "GRU -> LIS", "origem": "GRU", "destino": "LIS", "max_paradas": 1},
]

# Compara o mercado "br" com o padrão da API (sem mercado), só no primeiro mês.
for mercado in ("br", ""):
    rotulo = mercado or "padrão da API"
    print(f"=== Mercado: {rotulo} ===")
    for rota in testes:
        try:
            viagens = bot.buscar_rota(rota, meses[:1], inicio, limite,
                                      dur_min, dur_max, mercado, pausa=1.0)
        except bot.ErroAPI as e:
            print(f"  {rota['nome']}: FALHOU -> {e}")
            continue
        if not viagens:
            print(f"  {rota['nome']}: nenhuma viagem encontrada no mês {meses[0]}")
            continue
        v = viagens[0]
        print(f"  {rota['nome']}: {len(viagens)} viagens | mais barata R$ {v['preco']:,.2f} "
              f"({v['ida']} a {v['volta']}, {v['cia']}, {v['paradas']} par.)")
    print()