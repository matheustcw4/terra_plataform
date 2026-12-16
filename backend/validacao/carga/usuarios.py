"""Cria os 40 usuários do teste de carga no banco terra_carga (o container do tamanho do RDS).

2 admins (veem tudo), 30 técnicos (1 a 4 clientes cada, todas as fazendas deles) e 8 gestores (um cliente só).
Todos com a mesma senha de teste, gerada em carga.env. Grava usuarios.json com e-mail e perfil (sem a senha).
"""

import json
import random
import sys
from pathlib import Path

import psycopg

from app.core.seguranca import hash_da_senha

PASTA = Path(__file__).parent
SEMENTE = 20261215


def ler_env() -> dict[str, str]:
    valores = {}
    for linha in (PASTA / "carga.env").read_text(encoding="utf-8").splitlines():
        nome, valor = linha.split("=", 1)
        valores[nome] = valor
    return valores


def main() -> None:
    env = ler_env()
    sorteio = random.Random(SEMENTE)
    conexao = psycopg.connect(f"host=127.0.0.1 port=55470 dbname=terra_carga user=postgres "
                              f"password={env['POSTGRES_PASSWORD']}", autocommit=False)
    fazendas_por_cliente: dict[str, list[str]] = {}
    for fazenda_id, cliente in conexao.execute("SELECT id::text, proprietario FROM core.fazenda"):
        fazendas_por_cliente.setdefault(cliente, []).append(fazenda_id)
    clientes = sorted(fazendas_por_cliente)
    senha_hash = hash_da_senha(env["SENHA_DOS_USUARIOS"])
    conexao.execute("DELETE FROM core.usuario WHERE email LIKE 'carga%@teste.local'")

    perfis = ["admin"] * 2 + ["tecnico"] * 30 + ["gestor"] * 8
    usuarios = []
    for numero, perfil in enumerate(perfis, start=1):
        email = f"carga{numero:02d}@teste.local"
        usuario_id = conexao.execute(
            "INSERT INTO core.usuario (email, nome, senha_hash, eh_admin) VALUES (%s, %s, %s, %s) RETURNING id::text",
            (email, f"Carga {numero:02d} ({perfil})", senha_hash, perfil == "admin")).fetchone()[0]
        if perfil == "tecnico":
            escolhidos = sorteio.sample(clientes, sorteio.randint(1, 4))
        elif perfil == "gestor":
            escolhidos = [sorteio.choice(clientes)]
        else:
            escolhidos = []
        fazendas = [fazenda for cliente in escolhidos for fazenda in fazendas_por_cliente[cliente]]
        for fazenda_id in fazendas:
            conexao.execute("INSERT INTO core.usuario_fazenda (usuario_id, fazenda_id, papel) VALUES (%s, %s, %s)",
                            (usuario_id, fazenda_id, "tecnico" if perfil == "tecnico" else "cliente"))
        usuarios.append({"email": email, "perfil": perfil, "clientes": len(escolhidos), "fazendas": len(fazendas)})
    conexao.commit()
    (PASTA / "usuarios.json").write_text(json.dumps(usuarios, indent=1), encoding="utf-8")
    por_perfil: dict[str, list[int]] = {}
    for usuario in usuarios:
        por_perfil.setdefault(usuario["perfil"], []).append(usuario["fazendas"])
    for perfil, quantidades in por_perfil.items():
        print(f"{perfil}: {len(quantidades)} usuários, fazendas por usuário {min(quantidades)}–{max(quantidades)}")
    sys.exit(0)


if __name__ == "__main__":
    main()
