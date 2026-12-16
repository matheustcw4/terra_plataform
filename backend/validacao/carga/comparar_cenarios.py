"""Junta o resumo.json de cada cenário em tabelas Markdown (os cenários e as páginas)."""

import json
import sys
from pathlib import Path

PASTA = Path(__file__).parent / "resultados"
PAGINAS = ("versoes_do_plano", "previsto_realizado", "financeiro", "movimentacao", "vendas_abate", "vendas_em_pe",
           "compras", "nascimentos", "mortes", "transferencias", "pendencias", "analitico_pdf", "escopo", "login")


def consultas_por_pedido(resumo: dict) -> str:
    partes = resumo.get("consultas_ao_banco", "").split("|")
    if len(partes) != 2 or not partes[0].strip():
        return "-"
    return f"{int(partes[0]) / max(1, resumo['pedidos']):.0f}"


def main(nomes: list[str]) -> None:
    resumos = {nome: json.loads((PASTA / nome / "resumo.json").read_text(encoding="utf-8")) for nome in nomes}
    print("| cenário | pedidos/s | páginas p95 (ms) | até 1 s | até 2 s | erros | CPU API média/p90/máx | "
          "CPU banco média/p90/máx | conexões | consultas/pedido |")
    print("|---|---|---|---|---|---|---|---|---|---|")
    for nome, resumo in resumos.items():
        api = resumo["recursos"].get("terra_carga_api", {})
        banco = resumo["recursos"].get("terra_carga_db", {})
        print(f"| {nome} | {resumo['por_segundo']} | {resumo['paginas_p95']} | {resumo['paginas_ate_1s']}% | "
              f"{resumo['paginas_ate_2s']}% | {sum(resumo['erros'].values())} | "
              f"{api.get('cpu_media')}/{api.get('cpu_p90')}/{api.get('cpu_max')}% | "
              f"{banco.get('cpu_media')}/{banco.get('cpu_p90')}/{banco.get('cpu_max')}% | {resumo['conexoes_max']} | "
              f"{consultas_por_pedido(resumo)} |")
    print()
    print("| página | " + " | ".join(f"{nome} p50 / p95" for nome in resumos) + " | KB |")
    print("|---|" + "---|" * (len(resumos) + 1))
    for pagina in PAGINAS:
        celulas = []
        tamanho = "-"
        for resumo in resumos.values():
            medida = resumo["endpoints"].get(pagina)
            if medida:
                celulas.append(f"{medida['p50']} / {medida['p95']} (n={medida['n']})")
                tamanho = str(medida.get("kb_medio", "-"))
            else:
                celulas.append("-")
        print(f"| {pagina} | " + " | ".join(celulas) + f" | {tamanho} |")


if __name__ == "__main__":
    main(sys.argv[1:])
