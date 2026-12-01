from __future__ import annotations

from datetime import date
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, Request, UploadFile
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.api._shared import remover_temp, salvar_temp
from app.auth import PAPEIS_GLOBAIS
from app.db import get_db
from app.models import Usuario
from app.services import audiencias as audiencias_service
from app.services.auditoria import registrar
from app.services.empresas import listar_empresas
from app.web.auth import admin_logado_web, require_modulo_web
from app.web.menu import itens_menu
from app.web.templates import templates

router = APIRouter(prefix="/app/audiencias")

_acesso_eximia = require_modulo_web("AUDIENCIAS")


def _periodo_padrao(db: Session, ano: int | None, mes: int | None, quinzena: int | None) -> tuple[int, int, int]:
    """(ano, mes, quinzena) a usar: os três escolhidos explicitamente, ou —
    se qualquer um deles ainda não foi escolhido — a quinzena da audiência
    MAIS RECENTE registrada no sistema, não a quinzena correspondente a
    hoje no calendário (bug relatado pela Clara, 2026-12-01): logo no
    início de cada quinzena (dia 1 ou 16), antes da planilha daquele
    período ser importada, "hoje" cai numa quinzena ainda vazia — e como
    o seletor de empresa é obrigatório, uma tela carregada assim travava:
    nenhuma empresa aparecia pra escolher, e sem escolher uma não dava
    nem pra trocar de período pelo formulário. Sistema sem audiência
    nenhuma ainda cai no calendário mesmo, por falta de outra
    referência."""
    if ano is not None and mes is not None and quinzena is not None:
        return ano, mes, quinzena
    referencia = audiencias_service.data_mais_recente_com_audiencia(db) or date.today()
    return referencia.year, referencia.month, (1 if referencia.day <= 15 else 2)


def _contexto_base(
    db: Session, usuario: Usuario, ano: int | None = None, mes: int | None = None, quinzena: int | None = None,
) -> dict:
    # Só quem tem audiência nessa quinzena aparece no menu — a pedido da
    # Clara (2026-11-24, reforçado em 2026-12-01: a tela de resultado do
    # import chamava essa função sem passar por esse filtro, então uma
    # reimportação deixava o seletor de empresa de volta cheio, com todo
    # mundo — inclusive quem nunca teve audiência na quinzena de
    # referência).
    ano_padrao, mes_padrao, quinzena_padrao = _periodo_padrao(db, ano, mes, quinzena)
    periodo_ini, periodo_fim = audiencias_service.periodo_quinzenal(ano_padrao, mes_padrao, quinzena_padrao)
    ids_com_audiencia = audiencias_service.ids_empresas_com_audiencia(db, periodo_ini, periodo_fim)
    return {
        "usuario": usuario,
        "menu": itens_menu(db, usuario),
        "empresas": [e for e in listar_empresas(db, apenas_ativas=False) if e.id in ids_com_audiencia],
        "hoje": date.today(),
        # Período pré-selecionado no formulário quando a Clara ainda não
        # escolheu nada (ver audiencias.html) — mesma quinzena usada acima
        # pra filtrar o seletor de empresa, nunca dessincronizados.
        "padrao": {"ano": ano_padrao, "mes": mes_padrao, "quinzena": quinzena_padrao},
        "filtro": {},
        "resultado": None,
        "audiencias": None,
        "mensagem": None,
        "erro": None,
        "eh_admin": usuario.papel_global in PAPEIS_GLOBAIS,
    }


@router.get("")
def tela(
    request: Request,
    empresa: str | None = None,
    ano: int | None = None,
    mes: int | None = None,
    quinzena: int | None = None,
    mensagem: str | None = None,
    usuario: Usuario = Depends(_acesso_eximia),
    db: Session = Depends(get_db),
):
    contexto = _contexto_base(db, usuario, ano, mes, quinzena)
    contexto["mensagem"] = mensagem
    contexto["filtro"] = {"empresa": empresa, "ano": ano, "mes": mes, "quinzena": quinzena}

    if empresa and ano and mes and quinzena:
        try:
            periodo_ini, periodo_fim = audiencias_service.periodo_quinzenal(ano, mes, quinzena)
            resultado = audiencias_service.gerar_relatorio(db, empresa, periodo_ini, periodo_fim)
        except (LookupError, ValueError) as e:
            # LookupError (empresa não encontrada) e ValueError (regra de
            # negócio, ex.: faixa de preço não cadastrada) — a tela mostra o
            # mesmo erro inline pros dois; só a API (app/api/audiencias.py)
            # precisa diferenciar por status HTTP (auditoria M43).
            contexto["erro"] = str(e)
        else:
            registrar(db, usuario, "GEROU_RELATORIO_AUDIENCIAS", entidade="empresa_cliente", entidade_id=empresa)
            contexto["resultado"] = resultado
            # Lista EDITÁVEL com as audiências dessa empresa no período — só
            # admin, mesmo padrão de Laudos/duplicatas e Pendências.
            if contexto["eh_admin"]:
                contexto["audiencias"] = audiencias_service.listar_audiencias(db, empresa, periodo_ini, periodo_fim)
    return templates.TemplateResponse(request, "audiencias.html", contexto)


@router.post("/import")
async def importar(
    request: Request,
    arquivo: UploadFile,
    usuario: Usuario = Depends(_acesso_eximia),
    db: Session = Depends(get_db),
):
    erro = None
    mensagem = None
    path = None
    try:
        path = salvar_temp(arquivo)
        resumo = audiencias_service.importar_planilha(db, path)
    except ValueError as e:
        erro = str(e)
    else:
        registrar(db, usuario, "IMPORTOU_AUDIENCIAS", entidade="audiencia", detalhes=str(resumo))
        mensagem = (
            f"{resumo.linhas_novas} linha(s) nova(s) importada(s), "
            f"{resumo.linhas_atualizadas} atualizada(s) "
            f"({resumo.linhas_ja_existentes} já existiam sem mudança)."
        )
    finally:
        if path:
            remover_temp(path)
    # Montado DEPOIS do import (não antes) de propósito: assim o filtro
    # "só quem tem audiência na quinzena" já reflete os dados recém
    # importados, em vez de usar a lista de antes do upload.
    contexto = _contexto_base(db, usuario)
    contexto["erro"] = erro
    contexto["mensagem"] = mensagem
    return templates.TemplateResponse(request, "audiencias.html", contexto)


@router.post("/{audiencia_id}/editar")
def editar(
    audiencia_id: int,
    empresa: str = Form(...),
    ano: int = Form(...),
    mes: int = Form(...),
    quinzena: int = Form(...),
    data_recebimento: date = Form(...),
    nome_cliente: str = Form(...),
    cpf: str = Form(""),
    conciliadora: str = Form(""),
    advogada: str = Form(""),
    usuario: Usuario = Depends(admin_logado_web),
    db: Session = Depends(get_db),
):
    """Edita UMA audiência específica — a pedido da Clara (2026-11-25), pra
    corrigir um registro errado sem precisar reimportar a planilha
    inteira. Só Admin Superior/T.I."""
    editado = audiencias_service.editar_audiencia(
        db, audiencia_id, data_recebimento, nome_cliente, cpf or None, conciliadora or None, advogada or None,
    )
    if editado:
        registrar(db, usuario, "EDITOU_AUDIENCIA", entidade="audiencia", entidade_id=str(audiencia_id))
        mensagem = quote("Registro atualizado.")
    else:
        mensagem = quote("Esse registro já não existe mais (pode já ter sido excluído).")
    return RedirectResponse(
        f"/app/audiencias?empresa={quote(empresa)}&ano={ano}&mes={mes}&quinzena={quinzena}&mensagem={mensagem}",
        status_code=303,
    )


@router.post("/{audiencia_id}/excluir")
def excluir(
    audiencia_id: int,
    empresa: str = Form(...),
    ano: int = Form(...),
    mes: int = Form(...),
    quinzena: int = Form(...),
    usuario: Usuario = Depends(admin_logado_web),
    db: Session = Depends(get_db),
):
    """Exclui UMA audiência específica — a pedido da Clara (2026-11-25). Só
    Admin Superior/T.I."""
    excluido = audiencias_service.excluir_audiencia(db, audiencia_id)
    if excluido:
        registrar(db, usuario, "EXCLUIU_AUDIENCIA", entidade="audiencia", entidade_id=str(audiencia_id))
        mensagem = quote("Registro excluído.")
    else:
        mensagem = quote("Esse registro já não existe mais (pode já ter sido excluído).")
    return RedirectResponse(
        f"/app/audiencias?empresa={quote(empresa)}&ano={ano}&mes={mes}&quinzena={quinzena}&mensagem={mensagem}",
        status_code=303,
    )


@router.post("/apagar-tudo")
def apagar_tudo(
    usuario: Usuario = Depends(admin_logado_web),
    db: Session = Depends(get_db),
):
    """Apaga todo o histórico de audiências — irreversível; só Admin
    Superior/T.I. A confirmação (obrigatória, com o nome digitado)
    acontece no navegador antes desse POST — ver audiencias.html/
    static/app.js."""
    total = audiencias_service.apagar_todas_audiencias(db)
    registrar(db, usuario, "APAGOU_TODAS_AUDIENCIAS", entidade="audiencia", detalhes=f"{total} audiência(s) apagada(s)")
    mensagem = quote(f"{total} audiência(s) apagada(s). Pode importar a planilha do zero agora.")
    return RedirectResponse(f"/app/audiencias?mensagem={mensagem}", status_code=303)
