"""Teste rápido das estratégias com dados reais (só o 1º mês, sem Telegram e sem gravar histórico).

Uso (na pasta do projeto, com TRAVELPAYOUTS_TOKEN no .env):  python3 teste_local.py
"""
import json
from collections import defaultdict

import bot

with open("config.json", encoding="utf-8") as f:
    config = json.load(f)

inicio, limite, meses = bot.janela_de_busca(config)
perfis = bot.perfis_do_config(config)
estrategias = config.get("estrategias", {})
rotas = config["rotas"]
b = bot.Buscador(meses[:1], config.get("mercado", "br"), pausa=0.5)
b.mostrar_progresso = True
print(f"Mês testado: {meses[0]} | ida entre {inicio} e {limite}")
print("São umas 100 consultas (1 a 2 minutos). Cada linha abaixo é uma consulta à API.\n")

NOMES = {"hub": "escala em outra cidade", "posicionamento": "saindo de outra cidade",
         "open_jaw": "chegar por uma e voltar por outra"}

for destino in ("AMS", "TYO"):
    rota = next((r for r in rotas if r["destino"] == destino), None)
    if rota is None:
        continue
    try:
        diretas = b.ida_e_volta(rota["origem"], destino, rota.get("max_paradas", 1))
        perfis_rota = bot.perfis_da_rota(perfis, rota)
        dias_max = max(p["dias_max"] for p in perfis_rota)
        comb = bot.gerar_combinacoes(b, rota, rotas, estrategias, dias_max)
    except bot.ErroAPI as e:
        print("FALHOU ->", e)
        break

    print(f"\n== {rota['nome']} ({rota['origem']}⇄{destino}) ==")
    print(f"  bilhete único: {len(diretas)}"
          + (f" | mais barato R$ {diretas[0]['preco']:,.0f}" if diretas else ""))
    grupos = defaultdict(list)
    for c in comb:
        grupos[(c["tipo"], c["via"])].append(c)
    if not grupos:
        print("  nenhuma combinação formada neste mês")
    for (tipo, via), itens in sorted(grupos.items()):
        melhor = min(itens, key=lambda v: v["preco"])
        print(f"  {NOMES[tipo]} via {via}: {len(itens)} | melhor R$ {melhor['preco']:,.0f} "
              f"({melhor['ida']} a {melhor['volta']})")
    print()

print(f"Chamadas feitas: {b.chamadas}")