"""Regras do fluxo de AUDIÊNCIAS — portado de core/audiencias.py
(leitor-relatorio), adaptado para ler/gravar no banco.

Regras já auditadas em ARCHITECTURE.md seção 1.4: período quinzenal (1-15 /
16-fim), sem status (sempre solicitação), valor definido pela faixa do
acumulado mensal da empresa-cliente — a 2ª quinzena usa a faixa nova só para
as audiências novas, sem recalcular a 1ª quinzena.

Reimportar depois de CONCILIADORA/ADVOGADA serem corrigidas na planilha
ATUALIZA o registro existente (bug corrigido em 2026-11-24, mesma classe
de bug já visto em Laudos/TIPO e Pendências/PAGO — ver `importar_planilha`).
"""
from __future__ import annotations

import calendar
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import date

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.excel_reader import load_data_sheets
from app.models import Audiencia, FaixaAudiencia
from app.services.cartas import cnpj_valido
from app.services.empresas import get_or_create_empresa, resolver_empresa_por_nome
from app.utils import cell_text, normalize, parse_date_cell

_RE_SOMENTE_DIGITOS = re.compile(r"\D")


def _normalizar_cpf(cpf: str | None) -> str:
    """Só os dígitos do CPF (2026-10-13, auditoria M14) — usado SÓ na
    chave de deduplicação, nunca pra sobrescrever o valor gravado. Antes,
    a chave comparava o nome normalizado (sem acento/maiúscula) mas o CPF
    em texto cru (só `.strip()`): reimportar a mesma pessoa com o CPF
    formatado diferente entre uma planilha e outra ("123.456.789-01" vs
    "12345678901") criava uma duplicata silenciosa, inflando a contagem
    usada pra calcular a faixa de cobrança."""
    return _RE_SOMENTE_DIGITOS.sub("", cpf or "")

_logger = logging.getLogger("elite_sistem.import")

REQUIRED_HEADERS = ["EMPRESA", "NOME COMPLETO", "DATA DE RECEBIMENTO"]
CHAVE_DUPLICIDADE = ["DATA DE RECEBIMENTO", "EMPRESA", "NOME COMPLETO", "CPF"]


def periodo_quinzenal(ano: int, mes: int, quinzena: int) -> tuple[date, date]:
    # Validação explícita (2026-10-13, auditoria M13) — antes, qualquer
    # valor diferente de 1 (ex.: 0, 3, 99) caía silenciosamente no "else" e
    # devolvia o período da 2ª quinzena, sem erro. A tela só oferece 1/2,
    # mas a API aceita um inteiro livre.
    if quinzena not in (1, 2):
        raise ValueError(f"Quinzena inválida: {quinzena}. Use 1 ou 2.")
    if quinzena == 1:
        return date(ano, mes, 1), date(ano, mes, 15)
    ultimo_dia = calendar.monthrange(ano, mes)[1]
    return date(ano, mes, 16), date(ano, mes, ultimo_dia)


def _col(df, nome: str) -> str:
    for c in df.columns:
        if normalize(c) == normalize(nome):
            return c
    raise KeyError(f"Coluna '{nome}' não encontrada na planilha. Colunas disponíveis: {list(df.columns)}")


def _col_optional(df, nome: str) -> str | None:
    try:
        return _col(df, nome)
    except KeyError:
        return None


@dataclass
class ImportResumo:
    linhas_lidas: int = 0
    linhas_novas: int = 0
    linhas_ja_existentes: int = 0
    linhas_atualizadas: int = 0


def importar_planilha(db: Session, path: str) -> ImportResumo:
    inicio = time.perf_counter()
    df = load_data_sheets(path, REQUIRED_HEADERS, chave_duplicidade=CHAVE_DUPLICIDADE)
    if df.empty:
        raise ValueError(
            "Não encontrei nenhuma aba com as colunas 'EMPRESA' e 'NOME COMPLETO' nesta planilha."
        )

    col_empresa = _col(df, "EMPRESA")
    col_cliente = _col(df, "NOME COMPLETO")
    col_data = _col_optional(df, "DATA DE RECEBIMENTO") or _col(df, "DATA")
    col_cpf = _col_optional(df, "CPF")
    col_data_agendamento = _col_optional(df, "DATA DE AGENDAMENTO")
    col_conciliadora = _col_optional(df, "CONCILIADORA")
    col_advogada = _col_optional(df, "ADVOGADA")

    # dict (não set): reimportar depois de CONCILIADORA/ADVOGADA serem
    # corrigidas na planilha (bug real reportado pela Clara, 2026-11-24)
    # precisa ATUALIZAR o registro existente em vez de só contar "já
    # existe" e ignorar — mesma classe de bug já corrigida em Laudos (TIPO)
    # e Pendências (PAGO): a identidade contra o banco (empresa+data+
    # cliente+cpf) de propósito não inclui esses dois campos, porque eles
    # podem ser corrigidos entre uma importação e outra sem que isso
    # signifique "é uma audiência diferente".
    existentes: dict[tuple, Audiencia] = {
        (a.empresa_cliente_id, a.data_recebimento, normalize(a.nome_cliente), _normalizar_cpf(a.cpf)): a
        for a in db.scalars(select(Audiencia))
    }
    # Cache de empresa-cliente pro import inteiro — ver nota equivalente em
    # app/services/laudos.py e app/services/processos.py.
    empresa_cache: dict = {}

    resumo = ImportResumo()
    for _, row in df.iterrows():
        resumo.linhas_lidas += 1
        empresa_nome = cell_text(row.get(col_empresa))
        if not empresa_nome:
            continue
        data_val = parse_date_cell(row.get(col_data))
        if data_val is None:
            continue
        cliente = cell_text(row.get(col_cliente))
        if not cliente:
            continue
        cpf = cell_text(row.get(col_cpf)) if col_cpf else ""

        conciliadora = (cell_text(row.get(col_conciliadora)) or None) if col_conciliadora else None
        advogada = (cell_text(row.get(col_advogada)) or None) if col_advogada else None

        empresa = get_or_create_empresa(db, empresa_nome, cache=empresa_cache)
        chave = (empresa.id, data_val, normalize(cliente), _normalizar_cpf(cpf))
        audiencia_existente = existentes.get(chave)
        if audiencia_existente is not None:
            if (
                normalize(audiencia_existente.conciliadora) != normalize(conciliadora)
                or normalize(audiencia_existente.advogada) != normalize(advogada)
            ):
                audiencia_existente.conciliadora = conciliadora
                audiencia_existente.advogada = advogada
                resumo.linhas_atualizadas += 1
            else:
                resumo.linhas_ja_existentes += 1
            continue

        nova = Audiencia(
            empresa_cliente_id=empresa.id,
            nome_cliente=cliente,
            cpf=cpf or None,
            data_recebimento=data_val,
            data_agendamento=(cell_text(row.get(col_data_agendamento)) or None) if col_data_agendamento else None,
            conciliadora=conciliadora,
            advogada=advogada,
        )
        db.add(nova)
        existentes[chave] = nova
        resumo.linhas_novas += 1

    db.commit()
    _logger.info("import audiencias: %.1fs total — %s", time.perf_counter() - inicio, resumo)
    return resumo


def apagar_todas_audiencias(db: Session) -> int:
    """Apaga TODO o histórico de audiências — mesma "zona de perigo" já
    disponibilizada em Laudos (ver DECISIONS.md 2026-09-24), estendida aqui
    a pedido da Clara. Irreversível — a tela que chama isso exige
    confirmação explícita antes. Só audiências; não mexe em
    empresas-clientes nem em nenhum outro módulo."""
    total = db.scalar(select(func.count()).select_from(Audiencia)) or 0
    db.execute(delete(Audiencia))
    db.commit()
    return total


@dataclass
class AudienciasResult:
    empresa: str
    cnpj: str | None
    periodo_ini: date
    periodo_fim: date
    valor_unitario: float | None
    clientes: list[str] = field(default_factory=list)
    total: float | None = None
    quantidade_mes_anterior: int = 0
    quantidade_mes: int = 0
    faixa_inicio: int | None = None
    faixa_fim: int | None = None


@dataclass
class LinhaAudiencia:
    id: int
    data_recebimento: date
    nome_cliente: str
    cpf: str | None
    conciliadora: str | None
    advogada: str | None


def listar_audiencias(db: Session, empresa_nome: str, periodo_ini: date, periodo_fim: date) -> list[LinhaAudiencia]:
    """Audiências de uma empresa dentro do período (mesmo filtro de
    `gerar_relatorio`) — pra edição/exclusão individual (a pedido da
    Clara, 2026-11-25)."""
    empresa = resolver_empresa_por_nome(db, empresa_nome)
    if empresa is None:
        raise ValueError(f"A empresa '{empresa_nome}' não foi encontrada.")
    query = (
        select(Audiencia)
        .where(
            Audiencia.empresa_cliente_id == empresa.id,
            Audiencia.data_recebimento >= periodo_ini,
            Audiencia.data_recebimento <= periodo_fim,
        )
        .order_by(Audiencia.data_recebimento)
    )
    return [
        LinhaAudiencia(
            id=a.id, data_recebimento=a.data_recebimento, nome_cliente=a.nome_cliente,
            cpf=a.cpf, conciliadora=a.conciliadora, advogada=a.advogada,
        )
        for a in db.scalars(query)
    ]


def editar_audiencia(
    db: Session, audiencia_id: int, data_recebimento: date, nome_cliente: str,
    cpf: str | None, conciliadora: str | None, advogada: str | None,
) -> bool:
    """Edita UMA audiência específica — a pedido da Clara (2026-11-25), pra
    corrigir um registro errado sem precisar reimportar a planilha
    inteira. Devolve False se o id não existir."""
    a = db.get(Audiencia, audiencia_id)
    if a is None:
        return False
    a.data_recebimento = data_recebimento
    a.nome_cliente = nome_cliente
    a.cpf = cpf or None
    a.conciliadora = conciliadora or None
    a.advogada = advogada or None
    db.commit()
    return True


def excluir_audiencia(db: Session, audiencia_id: int) -> bool:
    """Exclui UMA audiência específica — a pedido da Clara (2026-11-25).
    Devolve False se o id não existir."""
    a = db.get(Audiencia, audiencia_id)
    if a is None:
        return False
    db.delete(a)
    db.commit()
    return True


def _clientes_no_periodo(db: Session, empresa_id: int, periodo_ini: date, periodo_fim: date) -> list[str]:
    query = select(Audiencia).where(
        Audiencia.empresa_cliente_id == empresa_id,
        Audiencia.data_recebimento >= periodo_ini,
        Audiencia.data_recebimento <= periodo_fim,
    )
    clientes = [a.nome_cliente for a in db.scalars(query) if a.nome_cliente]
    return sorted(clientes, key=normalize)


def _faixa_para_quantidade(db: Session, quantidade: int) -> FaixaAudiencia | None:
    for faixa in db.scalars(select(FaixaAudiencia).order_by(FaixaAudiencia.inicio)):
        if faixa.inicio <= quantidade <= faixa.fim:
            return faixa
    return None


def ids_empresas_com_audiencia(db: Session, periodo_ini: date, periodo_fim: date) -> set[int]:
    """IDs de empresa-cliente com pelo menos uma audiência no período
    informado — mesmo filtro de `_clientes_no_periodo`/`gerar_relatorio`.
    Usado pra filtrar o menu de empresas da tela (a pedido da Clara,
    2026-11-24: só mostrar quem tem resultado)."""
    query = select(Audiencia.empresa_cliente_id).where(
        Audiencia.data_recebimento >= periodo_ini,
        Audiencia.data_recebimento <= periodo_fim,
    )
    return set(db.scalars(query))


def data_mais_recente_com_audiencia(db: Session) -> date | None:
    """Última `data_recebimento` registrada no sistema inteiro (None se não
    houver audiência nenhuma) — usada pra escolher uma quinzena padrão que
    tenha dado de verdade (ver routes_audiencias.py), em vez de sempre usar
    a quinzena correspondente a hoje no calendário: essa, logo no início de
    cada período (dia 1 ou 16, antes da planilha daquele período ser
    importada), fica vazia e deixava a tela de Audiências parecendo
    quebrada pra Clara (2026-12-01) — nem uma empresa aparecia no seletor,
    e sendo ele obrigatório, não dava nem pra trocar de período pelo
    formulário."""
    return db.scalar(select(func.max(Audiencia.data_recebimento)))


def gerar_relatorio(
    db: Session,
    empresa_nome: str,
    periodo_ini: date,
    periodo_fim: date,
    cnpj: str | None = None,
) -> AudienciasResult:
    empresa = resolver_empresa_por_nome(db, empresa_nome)
    if empresa is None:
        # LookupError (não ValueError) de propósito — diferencia "recurso
        # não encontrado" (404) de "erro de regra de negócio" (a falta de
        # faixa de preço, logo abaixo, continua ValueError -> 422) pra quem
        # consome a API (auditoria M43, 2026-10-16).
        raise LookupError(f"A empresa '{empresa_nome}' não foi encontrada.")

    # Validação do CNPJ sobrescrito via parâmetro (2026-10-13, auditoria
    # M12) — antes, um CNPJ qualquer passado por query param aparecia no
    # PDF/Excel/JSON oficial no lugar do CNPJ cadastrado, sem nenhuma
    # checagem de formato (quem chama decide registrar a sobrescrita no
    # log de auditoria — ver app/api/audiencias.py).
    if cnpj and not cnpj_valido(cnpj):
        raise ValueError(f"CNPJ '{cnpj}' inválido.")

    clientes = _clientes_no_periodo(db, empresa.id, periodo_ini, periodo_fim)

    inicio_mes = date(periodo_ini.year, periodo_ini.month, 1)
    clientes_mes_anterior = (
        _clientes_no_periodo(db, empresa.id, inicio_mes, date(periodo_ini.year, periodo_ini.month, periodo_ini.day - 1))
        if periodo_ini.day > 1
        else []
    )
    quantidade_mes_anterior = len(clientes_mes_anterior)
    quantidade_mes = quantidade_mes_anterior + len(clientes)
    faixa = _faixa_para_quantidade(db, quantidade_mes) if clientes else None

    if clientes and faixa is None:
        raise ValueError(f"Não existe faixa de preço cadastrada para {quantidade_mes} audiências acumuladas no mês.")

    valor_unitario = faixa.valor if faixa else None
    total = valor_unitario * len(clientes) if valor_unitario is not None else None

    return AudienciasResult(
        empresa=empresa.nome,
        cnpj=cnpj or empresa.cnpj,
        periodo_ini=periodo_ini,
        periodo_fim=periodo_fim,
        valor_unitario=valor_unitario,
        clientes=clientes,
        total=total,
        quantidade_mes_anterior=quantidade_mes_anterior,
        quantidade_mes=quantidade_mes,
        faixa_inicio=faixa.inicio if faixa else None,
        faixa_fim=faixa.fim if faixa else None,
    )


def formatar_texto(result: AudienciasResult) -> str:
    from app.utils import format_brl

    linhas = [f"Empresa: {result.empresa.upper()}"]
    if result.cnpj:
        linhas.append(f"CNPJ: {result.cnpj}")
    linhas.append(f"Período: {result.periodo_ini.strftime('%d/%m/%Y')} -{result.periodo_fim.strftime('%d/%m/%Y')}")
    if result.valor_unitario is not None:
        linhas.append(f"Valor por audiência: {format_brl(result.valor_unitario)}")
    linhas.append(f"Quantidade solicitada no período: {len(result.clientes)}")
    linhas.append(f"Acumulado no mês: {result.quantidade_mes}")
    linhas.append("Clientes:")
    for i, nome in enumerate(result.clientes, start=1):
        linhas.append(f"{i} - {nome.upper()}")
    if result.total is not None:
        linhas.append(f"Total {format_brl(result.total)}")
    return "\n".join(linhas)
