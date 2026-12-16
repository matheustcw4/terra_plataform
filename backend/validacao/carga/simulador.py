"""Simula N pessoas usando o painel ao mesmo tempo, como no navegador, e mede a resposta da API e o uso das máquinas.

Cada pessoa entra (login), lê o escopo e repete um ciclo: escolhe um filtro no MENU (cliente, fazendas, safra ou ano,
às vezes alguns meses), o MENU pede as versões do plano, e ela abre de 2 a 5 páginas com uma pausa entre elas; às
vezes exporta o PDF (o boletim analítico) ou abre as pendências. O front guarda cada página já aberta com o mesmo
filtro (TanStack Query), então a mesma página com o mesmo filtro não é pedida duas vezes.

Uso: python simulador.py NOME --usuarios 40 --duracao 300 --rampa 60 --pausa 3 8 [--carga-etl]
Grava em resultados/NOME: pedidos.csv, recursos.csv, consultas.txt e resumo.json.
"""

import argparse
import asyncio
import csv
import json
import random
import statistics
import subprocess
import threading
import time
from pathlib import Path

import httpx

PASTA = Path(__file__).parent
BASE = "http://127.0.0.1:8091/api/v1"
CONTAINERS = ("terra_carga_api", "terra_carga_db")
PAGINAS = (("previsto_realizado", {}), ("financeiro", {}), ("movimentacao", {}), ("vendas", {"tipo": "abate"}),
           ("vendas", {"tipo": "em_pe"}), ("compras", {}), ("nascimentos", {}), ("mortes", {}),
           ("transferencias", {}))
# (início, fim, visão do PDF, peso): o mês de dezembro/2026 ainda não fechou
PERIODOS = (("2025-07", "2026-06", "safra", 40), ("2026-07", "2026-11", "safra", 30),
            ("2026-01", "2026-11", "civil", 20), ("2025-01", "2025-12", "civil", 10))
T0 = time.perf_counter()


def ler_env() -> dict[str, str]:
    valores = {}
    for linha in (PASTA / "carga.env").read_text(encoding="utf-8").splitlines():
        nome, valor = linha.split("=", 1)
        valores[nome] = valor
    return valores


def meses_do_periodo(inicio: str, fim: str) -> list[str]:
    ano, mes = int(inicio[:4]), int(inicio[5:])
    meses = []
    while f"{ano:04d}-{mes:02d}" <= fim:
        meses.append(f"{ano:04d}-{mes:02d}")
        mes += 1
        if mes == 13:
            ano, mes = ano + 1, 1
    return meses


class Pessoa:
    """Uma pessoa no painel: o login, o escopo e os ciclos de filtro e páginas."""

    def __init__(self, email: str, senha: str, sorteio: random.Random, pausa: tuple[float, float],
                 pedidos: list[dict]):
        self.email = email
        self.senha = senha
        self.sorteio = sorteio
        self.pausa = pausa
        self.pedidos = pedidos
        self.fazendas_por_cliente: dict[str, list[str]] = {}
        self.ja_vistas: set[tuple] = set()
        self.visao = "safra"

    async def pedir(self, cliente: httpx.AsyncClient, nome: str, metodo: str, caminho: str, **opcoes):
        inicio = time.perf_counter()
        try:
            resposta = await cliente.request(metodo, BASE + caminho, **opcoes)
            status = resposta.status_code
            tamanho = len(resposta.content)
        except httpx.HTTPError as erro:
            resposta = None
            status = type(erro).__name__
            tamanho = 0
        self.pedidos.append({"nome": nome, "status": status, "ms": round((time.perf_counter() - inicio) * 1000, 1),
                             "t": round(inicio - T0, 2), "usuario": self.email, "bytes": tamanho})
        return resposta

    async def esperar(self) -> None:
        await asyncio.sleep(self.sorteio.uniform(*self.pausa))

    async def entrar(self, cliente: httpx.AsyncClient) -> bool:
        resposta = await self.pedir(cliente, "login", "POST", "/auth/login",
                                    json={"email": self.email, "senha": self.senha})
        if resposta is None or resposta.status_code != 200:
            return False
        cliente.headers["Authorization"] = f"Bearer {resposta.json()['token']}"
        resposta = await self.pedir(cliente, "escopo", "GET", "/escopo")
        if resposta is None or resposta.status_code != 200:
            return False
        for fazenda in resposta.json()["fazendas"]:
            self.fazendas_por_cliente.setdefault(fazenda["cliente"], []).append(fazenda["id"])
        return bool(self.fazendas_por_cliente)

    def sortear_filtro(self) -> list[tuple[str, str]]:
        cliente = self.sorteio.choice(sorted(self.fazendas_por_cliente))
        fazendas = self.fazendas_por_cliente[cliente]
        if len(fazendas) > 1 and self.sorteio.random() < 0.4:
            fazendas = self.sorteio.sample(fazendas, self.sorteio.randint(1, min(2, len(fazendas))))
        inicio, fim, visao, _peso = self.sorteio.choices(PERIODOS, weights=[p[3] for p in PERIODOS])[0]
        parametros = [("fazendas", fazenda) for fazenda in fazendas] + [("inicio", inicio), ("fim", fim)]
        if self.sorteio.random() < 0.3:
            meses = meses_do_periodo(inicio, fim)
            for mes in sorted(self.sorteio.sample(meses, self.sorteio.randint(1, min(3, len(meses))))):
                parametros.append(("meses", mes))
        self.visao = visao
        return parametros

    async def ciclo(self, cliente: httpx.AsyncClient) -> None:
        filtro = self.sortear_filtro()
        await self.pedir(cliente, "versoes_do_plano", "GET", "/dashboards/versoes_do_plano", params=filtro)
        await self.esperar()
        for nome, extras in self.sorteio.sample(PAGINAS, self.sorteio.randint(2, 5)):
            parametros = filtro + list(extras.items())
            if nome in ("financeiro", "previsto_realizado") and self.sorteio.random() < 0.2:
                parametros += [("situacao", "pago"), ("situacao", "em_aberto")]
            chave = (nome, tuple(parametros))
            if chave in self.ja_vistas:
                continue
            self.ja_vistas.add(chave)
            rotulo = nome if nome != "vendas" else f"vendas_{extras['tipo']}"
            await self.pedir(cliente, rotulo, "GET", f"/dashboards/{nome}", params=parametros)
            await self.esperar()
        if self.sorteio.random() < 0.1:
            fazendas = [valor for chave, valor in filtro if chave == "fazendas"]
            await self.pedir(cliente, "pendencias", "GET", "/qualidade/pendencias",
                             params=[("fazendas", fazenda) for fazenda in fazendas])
        if self.sorteio.random() < 0.08:
            fazendas = [("fazendas", valor) for chave, valor in filtro if chave == "fazendas"]
            fim = dict(filtro)["fim"]
            await self.pedir(cliente, "analitico_pdf", "GET", "/dashboards/analitico",
                             params=fazendas + [("mes_referencia", fim), ("visao", self.visao)])
            await self.esperar()

    async def usar(self, atraso: float, fim: float) -> None:
        await asyncio.sleep(atraso)
        async with httpx.AsyncClient(timeout=120) as cliente:
            if not await self.entrar(cliente):
                return
            while time.perf_counter() < fim:
                await self.ciclo(cliente)


class Monitor(threading.Thread):
    """CPU e memória dos dois containers (docker stats) e as conexões abertas no banco, enquanto o teste roda."""

    def __init__(self, senha_do_banco: str):
        super().__init__(daemon=True)
        self.senha_do_banco = senha_do_banco
        self.amostras: list[dict] = []
        self.parar = threading.Event()

    def run(self) -> None:
        while not self.parar.is_set():
            saida = subprocess.run(["docker", "stats", "--no-stream", "--format",
                                    "{{.Name}};{{.CPUPerc}};{{.MemUsage}}", *CONTAINERS],
                                   capture_output=True, text=True).stdout
            conexoes = subprocess.run(["docker", "exec", "terra_carga_db", "psql", "-U", "postgres", "-At", "-c",
                                       "SELECT count(*) FROM pg_stat_activity WHERE datname = 'terra_carga'"],
                                      capture_output=True, text=True).stdout.strip()
            instante = round(time.perf_counter() - T0, 1)
            for linha in saida.strip().splitlines():
                nome, cpu, memoria = linha.split(";")
                self.amostras.append({"t": instante, "container": nome, "cpu": float(cpu.rstrip("%")),
                                      "memoria": memoria.split("/")[0].strip(), "conexoes": conexoes})


def psql(comando: str) -> str:
    return subprocess.run(["docker", "exec", "terra_carga_db", "psql", "-U", "postgres", "-d", "terra_carga", "-At",
                           "-F", " | ", "-c", comando], capture_output=True, text=True).stdout


def percentil(valores: list[float], fracao: float) -> float:
    ordenados = sorted(valores)
    if not ordenados:
        return 0.0
    posicao = min(len(ordenados) - 1, int(round(fracao * (len(ordenados) - 1))))
    return ordenados[posicao]


def resumir(pedidos: list[dict], amostras: list[dict], segundos: float) -> dict:
    por_nome: dict[str, list[float]] = {}
    erros: dict[str, int] = {}
    for pedido in pedidos:
        por_nome.setdefault(pedido["nome"], []).append(pedido["ms"])
        if pedido["status"] != 200:
            erros[f"{pedido['nome']}:{pedido['status']}"] = erros.get(f"{pedido['nome']}:{pedido['status']}", 0) + 1
    paginas = [p["ms"] for p in pedidos if p["nome"] not in ("login", "escopo", "analitico_pdf") and p["status"] == 200]
    resumo = {"pedidos": len(pedidos), "por_segundo": round(len(pedidos) / segundos, 1), "erros": erros,
              "paginas_ate_1s": round(100 * sum(1 for ms in paginas if ms <= 1000) / max(1, len(paginas)), 1),
              "paginas_ate_2s": round(100 * sum(1 for ms in paginas if ms <= 2000) / max(1, len(paginas)), 1),
              "paginas_p95": round(percentil(paginas, 0.95)), "endpoints": {}, "recursos": {}}
    for nome, tempos in sorted(por_nome.items()):
        tamanhos = [p["bytes"] for p in pedidos if p["nome"] == nome]
        resumo["endpoints"][nome] = {"n": len(tempos), "kb_medio": round(statistics.mean(tamanhos) / 1024, 1),
                                     "p50": round(statistics.median(tempos)),
                                     "p95": round(percentil(tempos, 0.95)), "p99": round(percentil(tempos, 0.99)),
                                     "max": round(max(tempos))}
    for container in CONTAINERS:
        cpus = [a["cpu"] for a in amostras if a["container"] == container]
        if cpus:
            resumo["recursos"][container] = {"cpu_media": round(statistics.mean(cpus)), "cpu_max": round(max(cpus)),
                                             "cpu_p90": round(percentil(cpus, 0.9))}
    conexoes = [int(a["conexoes"]) for a in amostras if a["conexoes"].isdigit()]
    resumo["conexoes_max"] = max(conexoes) if conexoes else None
    return resumo


def gravar(pasta: Path, pedidos: list[dict], amostras: list[dict], resumo: dict) -> None:
    pasta.mkdir(parents=True, exist_ok=True)
    for nome, linhas in (("pedidos.csv", pedidos), ("recursos.csv", amostras)):
        if linhas:
            with open(pasta / nome, "w", newline="", encoding="utf-8") as arquivo:
                escritor = csv.DictWriter(arquivo, fieldnames=list(linhas[0]))
                escritor.writeheader()
                escritor.writerows(linhas)
    consultas = psql("SELECT calls, round(total_exec_time)::int AS total_ms, round(mean_exec_time::numeric, 1) AS "
                     "media_ms, left(regexp_replace(query, '\\s+', ' ', 'g'), 160) FROM pg_stat_statements "
                     "WHERE dbid = (SELECT oid FROM pg_database WHERE datname = 'terra_carga') "
                     "ORDER BY total_exec_time DESC LIMIT 15")
    totais = psql("SELECT sum(calls), round(sum(total_exec_time)) FROM pg_stat_statements "
                  "WHERE dbid = (SELECT oid FROM pg_database WHERE datname = 'terra_carga')")
    (pasta / "consultas.txt").write_text(f"total (chamadas | ms): {totais}\n{consultas}", encoding="utf-8")
    resumo["consultas_ao_banco"] = totais.strip()
    (pasta / "resumo.json").write_text(json.dumps(resumo, indent=1, ensure_ascii=False), encoding="utf-8")


async def rodar(argumentos: argparse.Namespace) -> None:
    env = ler_env()
    usuarios = json.loads((PASTA / "usuarios.json").read_text(encoding="utf-8"))[:argumentos.usuarios]
    pedidos: list[dict] = []
    psql("SELECT pg_stat_statements_reset()")
    monitor = Monitor(env["POSTGRES_PASSWORD"])
    monitor.start()
    inicio = time.perf_counter()
    fim = inicio + argumentos.rampa + argumentos.duracao
    pessoas = []
    for numero, usuario in enumerate(usuarios):
        sorteio = random.Random(f"{argumentos.nome}-{numero}")
        pessoa = Pessoa(usuario["email"], env["SENHA_DOS_USUARIOS"], sorteio, tuple(argumentos.pausa), pedidos)
        atraso = argumentos.rampa * numero / max(1, len(usuarios))
        pessoas.append(pessoa.usar(atraso, fim))
    await asyncio.gather(*pessoas)
    segundos = time.perf_counter() - inicio
    monitor.parar.set()
    monitor.join(timeout=10)
    resumo = resumir(pedidos, monitor.amostras, segundos)
    resumo["cenario"] = vars(argumentos)
    gravar(PASTA / "resultados" / argumentos.nome, pedidos, monitor.amostras, resumo)
    print(json.dumps(resumo, indent=1, ensure_ascii=False))


def main() -> None:
    leitor = argparse.ArgumentParser()
    leitor.add_argument("nome")
    leitor.add_argument("--usuarios", type=int, default=40)
    leitor.add_argument("--duracao", type=float, default=300, help="segundos depois da rampa")
    leitor.add_argument("--rampa", type=float, default=60, help="segundos para todos entrarem")
    leitor.add_argument("--pausa", type=float, nargs=2, default=(3, 8), help="pausa entre cliques, em segundos")
    asyncio.run(rodar(leitor.parse_args()))


if __name__ == "__main__":
    main()
