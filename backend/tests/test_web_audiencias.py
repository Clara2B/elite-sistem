"""Tela /app/audiencias — a pedido da Clara (2026-12-01): o seletor de
"Empresa" só deve listar quem de fato tem audiência na quinzena de
referência (mesmo padrão de Laudos). Esse filtro já existia na rota GET,
mas a rota de import (POST /import) montava o contexto ANTES do filtro
(e antes do próprio import rodar) — reimportar a planilha fazia o
seletor voltar a mostrar TODAS as empresas, inclusive quem nunca teve
audiência na quinzena atual."""
from __future__ import annotations

import io
from datetime import date

import openpyxl
from sqlalchemy import select

from app.auth import hash_senha
from app.models import Audiencia, Usuario
from app.services import audiencias as audiencias_service
from app.services.empresas import get_or_create_empresa


def _logar_admin(db, client, email="admin.audiencias.web@teste.local"):
    db.add(Usuario(nome="Admin", email=email, senha_hash=hash_senha("certa"), papel_global="ADMIN_SUPERIOR"))
    db.commit()
    client.post("/login", data={"email": email, "senha": "certa"})


def _quinzena_atual() -> tuple[int, int, int]:
    hoje = date.today()
    return hoje.year, hoje.month, (1 if hoje.day <= 15 else 2)


def _planilha_audiencia_bytes(empresa_nome: str, data_recebimento: date) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["EMPRESA", "NOME COMPLETO", "DATA DE RECEBIMENTO", "CPF"])
    ws.append([empresa_nome, "Fulano de Tal", data_recebimento, "111.111.111-11"])
    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


def test_import_filtra_seletor_de_empresa_pela_quinzena_atual(client, db):
    _logar_admin(db, client)
    ano, mes, quinzena = _quinzena_atual()
    periodo_ini, _ = audiencias_service.periodo_quinzenal(ano, mes, quinzena)

    # Empresa com audiência FORA da quinzena atual — não deve aparecer.
    fora = get_or_create_empresa(db, "EMPRESA FORA DA QUINZENA")
    db.add(Audiencia(empresa_cliente_id=fora.id, nome_cliente="Ciclano", data_recebimento=date(2020, 1, 5)))
    db.commit()

    # A planilha importada traz uma empresa NOVA com audiência DENTRO da
    # quinzena atual — precisa aparecer no seletor já nesse mesmo request
    # (contexto montado depois do import, não antes).
    arquivo = _planilha_audiencia_bytes("EMPRESA DENTRO DA QUINZENA", periodo_ini)
    resposta = client.post(
        "/app/audiencias/import",
        files={"arquivo": ("audiencias.xlsx", arquivo, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    )

    assert resposta.status_code == 200
    assert "1 linha(s) nova(s) importada(s)" in resposta.text
    assert "EMPRESA DENTRO DA QUINZENA" in resposta.text
    assert "EMPRESA FORA DA QUINZENA" not in resposta.text
    assert db.scalar(select(Audiencia).where(Audiencia.nome_cliente == "Fulano de Tal")) is not None
