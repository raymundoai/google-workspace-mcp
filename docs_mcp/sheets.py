"""
Edição de valores em Google Sheets via Sheets API v4, complementando o
conector nativo do Google Drive (que cria e lê planilhas, mas não escreve).

Reaproveita a autenticação de `google_docs.py`: mesma pessoa, mesmo refresh
token, mesmo client OAuth — só o escopo pedido na autorização muda (acrescenta
`spreadsheets` a `documents`). Por isso este módulo não tem rotas /oauth
próprias: quem ainda não tiver o escopo de Sheets recebe o mesmo erro de
"reautorize" que um token expirado geraria (a falha vem de dentro de
`_credentials`, importada daqui).

Diferente de um Google Doc — um fluxo de texto contínuo, onde `editar_texto`
busca por CONTEÚDO —, uma planilha é endereçada por COORDENADA (notação A1).
Não existe aqui um equivalente à garantia de "essa ocorrência é única" do
`replaceAllText`: o mesmo valor pode aparecer legitimamente em várias linhas
de uma tabela, então repetição não é sinal de erro. A proteção muda de
natureza — não é recusar por ambiguidade, é escrever só no endereço exato que
foi pedido e sempre ler de volta o que realmente ficou gravado.
"""

from __future__ import annotations

import re
from typing import Any

from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from .google_docs import EdicaoRecusada, _cor_rgb, _credentials

# Tokens de erro que o Sheets escreve na própria célula quando uma fórmula
# falha. Usado para avisar em vez de reportar sucesso silenciosamente quando
# o valor gravado foi, na prática, um erro — ex.: fórmula com sintaxe do
# idioma errado (ponto decimal numa planilha PT-BR, que espera vírgula).
_ERROS_FORMULA = {"#ERROR!", "#REF!", "#VALUE!", "#NAME?", "#DIV/0!", "#N/A", "#NULL!"}


def _aviso_erro_formula(linhas: list[list[Any]]) -> str | None:
    achados = sorted({v for linha in linhas for v in linha if v in _ERROS_FORMULA})
    if not achados:
        return None
    return (
        f"A leitura de confirmação encontrou célula(s) com erro de fórmula: {', '.join(achados)}. "
        "Causa comum: fórmula escrita com a sintaxe do idioma errado — planilha em PT-BR espera "
        'vírgula decimal e ponto e vírgula como separador de argumento (ex.: "=SOMA(A1;A2)", não '
        '"=SOMA(A1,A2)"; "=90,5*1,1", não "=90.5*1.1"). Confira a fórmula enviada.'
    )


def _service(usuario: str):
    return build("sheets", "v4", credentials=_credentials(usuario), cache_discovery=False)


def _traduzir_http(exc: HttpError, spreadsheet_id: str) -> Exception:
    status = getattr(exc.resp, "status", None)
    if status == 404:
        return EdicaoRecusada(
            f"Planilha {spreadsheet_id} não encontrada. Confirme o ID — ele vem da busca "
            "do conector do Google Drive. Um .xlsx que não foi convertido para Planilhas "
            "Google nativo não serve."
        )
    if status == 403:
        return EdicaoRecusada(
            f"Sem permissão de edição na planilha {spreadsheet_id}. Confirme que a conta "
            "autorizada é dona do arquivo ou tem acesso de editor."
        )
    if status == 400:
        return EdicaoRecusada(
            f'A planilha recusou a operação: {exc}. Confira se o intervalo está em notação '
            'A1 válida (ex.: "Página1!B2:B5") e se a aba existe.'
        )
    return exc


def ler_valores(
    usuario: str, spreadsheet_id: str, intervalo: str | None = None
) -> dict[str, Any]:
    """Lê valores com o endereço A1 real de cada intervalo devolvido.

    Sem `intervalo`, lê todas as abas da planilha inteira, numa chamada só
    (`batchGet`). Com `intervalo` (ex.: "Página1!B2:D10" ou só "Página1" para
    a aba inteira), lê só aquele trecho.

    `valueRenderOption=FORMATTED_VALUE`: os valores vêm como aparecem na tela
    (ex.: "R$ 950,00"), não como número cru nem serial de data — é o que faz
    sentido para alguém (ou algo) lendo a planilha como um humano leria.
    """
    service = _service(usuario)
    try:
        if intervalo:
            resp = (
                service.spreadsheets()
                .values()
                .get(spreadsheetId=spreadsheet_id, range=intervalo, valueRenderOption="FORMATTED_VALUE")
                .execute()
            )
            intervalos_lidos = [resp]
        else:
            meta = (
                service.spreadsheets()
                .get(spreadsheetId=spreadsheet_id, fields="sheets.properties.title")
                .execute()
            )
            titulos = [s["properties"]["title"] for s in meta.get("sheets", [])]
            if not titulos:
                raise EdicaoRecusada("A planilha não tem nenhuma aba.")
            resp = (
                service.spreadsheets()
                .values()
                .batchGet(spreadsheetId=spreadsheet_id, ranges=titulos, valueRenderOption="FORMATTED_VALUE")
                .execute()
            )
            intervalos_lidos = resp.get("valueRanges", [])
    except HttpError as exc:
        raise _traduzir_http(exc, spreadsheet_id) from exc

    planilhas = []
    for vr in intervalos_lidos:
        rng = vr.get("range", "")
        aba = rng.split("!", 1)[0].strip("'") if "!" in rng else rng
        planilhas.append({"aba": aba, "intervalo": rng, "valores": vr.get("values", [])})
    return {"planilhas": planilhas}


def escrever_valores(
    usuario: str, spreadsheet_id: str, atualizacoes: list[dict[str, Any]]
) -> dict[str, Any]:
    """Escreve em uma ou mais faixas de células, atômico, e lê de volta o que
    ficou gravado — a confirmação substitui a garantia de "ocorrência única"
    que não faz sentido aqui (ver docstring do módulo).

    `atualizacoes`: lista de `{"intervalo": <A1>, "valores": [[...]]}`, cada
    "valores" uma lista de linhas (cada linha uma lista de células).

    `valueInputOption=USER_ENTERED`: números, datas, porcentagens e fórmulas
    (texto começando com "=") são interpretados como se alguém tivesse
    digitado direto na planilha — não como texto literal.

    Fórmula segue o IDIOMA da planilha, não uma sintaxe universal — testado
    contra a API real: "=90,5*1,1" calcula certo numa planilha em PT-BR,
    "=90.5*1.1" (ponto decimal) dá `#ERROR!` na mesma planilha. Se a leitura
    de confirmação encontrar célula com erro de fórmula, o retorno traz
    `atencao_formula` — confira antes de dar a tarefa como concluída.
    """
    if not atualizacoes:
        raise EdicaoRecusada("Nenhuma atualização informada.")
    for a in atualizacoes:
        if not isinstance(a, dict) or "intervalo" not in a or "valores" not in a:
            raise EdicaoRecusada('Cada atualização precisa ter "intervalo" e "valores".')
        if not isinstance(a["valores"], list) or not all(isinstance(linha, list) for linha in a["valores"]):
            raise EdicaoRecusada(
                f'"valores" precisa ser uma lista de linhas (lista de listas): {a["intervalo"]!r}'
            )

    service = _service(usuario)
    data = [{"range": a["intervalo"], "values": a["valores"]} for a in atualizacoes]
    try:
        resp = (
            service.spreadsheets()
            .values()
            .batchUpdate(
                spreadsheetId=spreadsheet_id,
                body={"valueInputOption": "USER_ENTERED", "data": data},
            )
            .execute()
        )
    except HttpError as exc:
        raise _traduzir_http(exc, spreadsheet_id) from exc

    try:
        confirmacao = (
            service.spreadsheets()
            .values()
            .batchGet(
                spreadsheetId=spreadsheet_id,
                ranges=[a["intervalo"] for a in atualizacoes],
                valueRenderOption="FORMATTED_VALUE",
            )
            .execute()
        )
    except HttpError as exc:
        raise _traduzir_http(exc, spreadsheet_id) from exc

    gravado = [
        {"intervalo": vr.get("range", ""), "valores_gravados": vr.get("values", [])}
        for vr in confirmacao.get("valueRanges", [])
    ]

    resultado = {
        "spreadsheet_id": spreadsheet_id,
        "total_celulas_atualizadas": resp.get("totalUpdatedCells", 0),
        "atualizacoes": gravado,
        "link": f"https://docs.google.com/spreadsheets/d/{spreadsheet_id}/edit",
    }
    aviso = _aviso_erro_formula([linha for g in gravado for linha in g["valores_gravados"]])
    if aviso:
        resultado["atencao_formula"] = aviso
    return resultado


# ---------------------------------------------------------------------------
# Tabelas nativas do Sheets ("Converter para tabela"). Família de API
# diferente de `ler_valores`/`escrever_valores`: aquelas usam
# `spreadsheets.values.*` (conteúdo de célula); tabela é estrutura, então usa
# o `spreadsheets.batchUpdate` estrutural — mesmo escopo `spreadsheets` já
# concedido, endpoint diferente. Ver docs-mcp/README.md para o motivo de
# existir: o Sheets nativo NÃO expande a tabela quando se digita uma linha
# logo abaixo dela na interface (limitação documentada do produto, não bug
# daqui) — `adicionar_linha_tabela` resolve isso indo pela API certa
# (AppendCellsRequest com tableId), que expande de verdade.
# ---------------------------------------------------------------------------

# Nomes em PT-BR para os tipos que fazem sentido numa planilha de controle
# comum. A API tem mais (FILES_CHIP, PEOPLE_CHIP, FINANCE_CHIP, PLACE_CHIP,
# RATINGS_CHIP) — smart chips ligados a Drive/contatos/etc., fora de escopo
# até aparecer necessidade concreta.
TIPOS_COLUNA = {
    "texto": "TEXT",
    "numero": "DOUBLE",
    "moeda": "CURRENCY",
    "porcentagem": "PERCENT",
    "data": "DATE",
    "hora": "TIME",
    "data_hora": "DATE_TIME",
    "sim_nao": "BOOLEAN",
    "dropdown": "DROPDOWN",
}


def _col_para_indice(col: str) -> int:
    """'A' -> 0, 'B' -> 1, 'Z' -> 25, 'AA' -> 26."""
    n = 0
    for ch in col.upper():
        n = n * 26 + (ord(ch) - ord("A") + 1)
    return n - 1


def _indice_para_col(n: int) -> str:
    """0 -> 'A', 25 -> 'Z', 26 -> 'AA'. Inverso de `_col_para_indice`."""
    n += 1
    letras = ""
    while n:
        n, r = divmod(n - 1, 26)
        letras = chr(65 + r) + letras
    return letras


def _grid_range(service, spreadsheet_id: str, intervalo: str) -> dict[str, Any]:
    """'Aba!A1:E10' ou 'Aba!A1' (célula única) -> GridRange (sheetId +
    índices 0-based, fim exclusivo).

    Sempre um retângulo fechado nas quatro pontas — recusa intervalo aberto
    ("A:E", "A1:E") porque nem toda operação que usa isto sabe lidar com um
    fim indefinido (`criar_tabela` precisa saber onde a tabela termina).
    Coluna/linha inteira não implementado ainda; se aparecer necessidade
    concreta (ex.: formatar uma coluna toda), estender aqui.
    """
    if "!" not in intervalo:
        raise EdicaoRecusada('intervalo precisa incluir o nome da aba, ex.: "Página1!A1:E10".')
    aba, celulas = intervalo.split("!", 1)
    aba = aba.strip("'")

    m = re.match(r"^([A-Za-z]+)(\d+)(?::([A-Za-z]+)(\d+))?$", celulas.strip())
    if not m:
        raise EdicaoRecusada(
            f'Intervalo "{celulas}" precisa ser limitado nas quatro pontas, ex.: "A1:E10" ou '
            'uma célula única "A1". Coluna ou linha inteira ("A:E") não é aceito.'
        )
    c1, r1, c2, r2 = m.groups()
    if c2 is None:  # célula única: início e fim coincidem
        c2, r2 = c1, r1

    try:
        meta = service.spreadsheets().get(
            spreadsheetId=spreadsheet_id, fields="sheets.properties(sheetId,title)"
        ).execute()
    except HttpError as exc:
        raise _traduzir_http(exc, spreadsheet_id) from exc
    sheet_id = next(
        (s["properties"]["sheetId"] for s in meta.get("sheets", []) if s["properties"]["title"] == aba),
        None,
    )
    if sheet_id is None:
        raise EdicaoRecusada(f'Aba "{aba}" não encontrada na planilha.')

    return {
        "sheetId": sheet_id,
        "startRowIndex": int(r1) - 1,
        "endRowIndex": int(r2),
        "startColumnIndex": _col_para_indice(c1),
        "endColumnIndex": _col_para_indice(c2) + 1,
    }


def criar_tabela(
    usuario: str,
    spreadsheet_id: str,
    intervalo: str,
    nome: str,
    colunas: list[dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Converte um intervalo em tabela nativa do Sheets ("Converter para
    tabela" do menu, via API).

    `intervalo`: precisa incluir a linha de cabeçalho e ser fechado nas
    quatro pontas, ex.: "Página1!A1:E10".

    `colunas`: opcional, na mesma ordem esquerda→direita do intervalo. Cada
    posição é `None` (Sheets decide o tipo sozinho a partir dos dados) ou
    `{"nome": str, "tipo": <chave de TIPOS_COLUNA>, "opcoes": [...]}` —
    `opcoes` obrigatório quando `tipo` é "dropdown".
    """
    if not nome or not nome.strip():
        raise EdicaoRecusada("Informe o nome da tabela.")

    service = _service(usuario)
    grid_range = _grid_range(service, spreadsheet_id, intervalo)

    largura = grid_range["endColumnIndex"] - grid_range["startColumnIndex"]
    if colunas and len(colunas) > largura:
        raise EdicaoRecusada(
            f'"colunas" tem {len(colunas)} entrada(s), mas o intervalo só tem {largura} '
            "coluna(s). Confira se colunas está na mesma ordem e largura do intervalo."
        )

    table: dict[str, Any] = {"name": nome, "range": grid_range}
    if colunas:
        propriedades = []
        for i, col in enumerate(colunas):
            if not col:
                continue
            entrada: dict[str, Any] = {"columnIndex": i}
            if col.get("nome"):
                entrada["columnName"] = col["nome"]
            tipo = col.get("tipo")
            if tipo:
                if tipo not in TIPOS_COLUNA:
                    raise EdicaoRecusada(
                        f'Tipo de coluna "{tipo}" inválido. Use: {", ".join(TIPOS_COLUNA)}.'
                    )
                entrada["columnType"] = TIPOS_COLUNA[tipo]
                if tipo == "dropdown":
                    opcoes = col.get("opcoes") or []
                    if not opcoes:
                        raise EdicaoRecusada(
                            f'Coluna dropdown "{col.get("nome", i)}" precisa de "opcoes".'
                        )
                    entrada["dataValidationRule"] = {
                        "condition": {
                            "type": "ONE_OF_LIST",
                            "values": [{"userEnteredValue": o} for o in opcoes],
                        }
                    }
            propriedades.append(entrada)
        if propriedades:
            table["columnProperties"] = propriedades

    try:
        resp = service.spreadsheets().batchUpdate(
            spreadsheetId=spreadsheet_id,
            body={"requests": [{"addTable": {"table": table}}]},
        ).execute()
    except HttpError as exc:
        raise _traduzir_http(exc, spreadsheet_id) from exc

    criada = resp.get("replies", [{}])[0].get("addTable", {}).get("table", {})
    return {
        "tabela_id": criada.get("tableId"),
        "nome": criada.get("name", nome),
        "intervalo": intervalo,
        "link": f"https://docs.google.com/spreadsheets/d/{spreadsheet_id}/edit",
    }


def formatar_celulas(
    usuario: str,
    spreadsheet_id: str,
    intervalo: str,
    negrito: bool | None = None,
    italico: bool | None = None,
    tamanho_fonte: int | None = None,
    cor_fonte: str | None = None,
    cor_preenchimento: str | None = None,
) -> dict[str, Any]:
    """Aplica negrito, itálico, tamanho de fonte e/ou cor (fonte e
    preenchimento) num intervalo de células — o equivalente Sheets do
    `formatar_texto` de Docs, mas por COORDENADA (`RepeatCellRequest` sobre um
    `GridRange`), não por busca de texto: célula não tem "conteúdo único" para
    localizar, tem endereço.

    `intervalo`: retângulo fechado ou célula única, ex.: "Página1!A1:B1" ou
    "Página1!A1". Coluna/linha inteira não suportado ainda.

    Cada parâmetro None não é alterado; os outros aplicam de vez (não dá pra
    "ligar/desligar" cor — passar `cor_fonte` define a cor, não removê-la).
    """
    text_format: dict[str, Any] = {}
    if negrito is not None:
        text_format["bold"] = negrito
    if italico is not None:
        text_format["italic"] = italico
    if tamanho_fonte is not None:
        text_format["fontSize"] = tamanho_fonte
    if cor_fonte is not None:
        text_format["foregroundColorStyle"] = {"rgbColor": _cor_rgb(cor_fonte)}

    cell_format: dict[str, Any] = {}
    if text_format:
        cell_format["textFormat"] = text_format
    if cor_preenchimento is not None:
        cell_format["backgroundColorStyle"] = {"rgbColor": _cor_rgb(cor_preenchimento)}

    if not cell_format:
        raise EdicaoRecusada(
            "Informe ao menos um: negrito, italico, tamanho_fonte, cor_fonte ou cor_preenchimento."
        )

    service = _service(usuario)
    grid_range = _grid_range(service, spreadsheet_id, intervalo)

    subcampos = []
    if "textFormat" in cell_format:
        subcampos += [f"textFormat.{k}" for k in text_format]
    if "backgroundColorStyle" in cell_format:
        subcampos.append("backgroundColorStyle")
    fields = "userEnteredFormat(" + ",".join(subcampos) + ")"

    try:
        service.spreadsheets().batchUpdate(
            spreadsheetId=spreadsheet_id,
            body={"requests": [{
                "repeatCell": {
                    "range": grid_range,
                    "cell": {"userEnteredFormat": cell_format},
                    "fields": fields,
                }
            }]},
        ).execute()
    except HttpError as exc:
        raise _traduzir_http(exc, spreadsheet_id) from exc

    return {
        "intervalo": intervalo,
        "aplicado": {
            k: v for k, v in {
                "negrito": negrito, "italico": italico, "tamanho_fonte": tamanho_fonte,
                "cor_fonte": cor_fonte, "cor_preenchimento": cor_preenchimento,
            }.items() if v is not None
        },
        "link": f"https://docs.google.com/spreadsheets/d/{spreadsheet_id}/edit",
    }


def _valor_para_extended(v: Any) -> dict[str, Any]:
    """Python -> ExtendedValue do Sheets. `AppendCellsRequest` é estrutural:
    diferente de `values.update` (USER_ENTERED, que interpreta sozinho),
    aqui é preciso dizer o TIPO de cada valor explicitamente."""
    if isinstance(v, bool):
        return {"boolValue": v}
    if isinstance(v, (int, float)):
        return {"numberValue": v}
    s = str(v)
    if s.startswith("="):
        return {"formulaValue": s}
    return {"stringValue": s}


def _todas_tabelas(service, spreadsheet_id: str) -> list[tuple[str, dict[str, Any]]]:
    """[(aba_titulo, table_dict), ...] de toda a planilha — usado tanto por
    `listar_tabelas` quanto por `adicionar_linha_tabela` (achar a tabela pelo
    id antes de escrever)."""
    try:
        meta = service.spreadsheets().get(
            spreadsheetId=spreadsheet_id,
            fields="sheets(properties(title),tables(tableId,name,range,columnProperties))",
        ).execute()
    except HttpError as exc:
        raise _traduzir_http(exc, spreadsheet_id) from exc
    return [
        (sh["properties"]["title"], t)
        for sh in meta.get("sheets", [])
        for t in sh.get("tables", [])
    ]


def _gridrange_para_a1(aba: str, rng: dict[str, int]) -> str:
    return (
        f"{aba}!{_indice_para_col(rng['startColumnIndex'])}{rng['startRowIndex'] + 1}:"
        f"{_indice_para_col(rng['endColumnIndex'] - 1)}{rng['endRowIndex']}"
    )


def listar_tabelas(usuario: str, spreadsheet_id: str, aba: str | None = None) -> dict[str, Any]:
    """Lista as tabelas nativas já existentes na planilha, com o `tableId` de
    cada uma — inclusive as criadas manualmente pela interface ("Converter
    para tabela" do menu), que não têm ID disponível em nenhum outro lugar.

    Use antes de `adicionar_linha_tabela` sempre que a tabela não tiver sido
    criada NESTA conversa por `criar_tabela`: sem isso não há como saber o
    `tableId`, e `adicionar_linha_tabela` recusa sem ele.

    Sem `aba`, lista de todas as abas da planilha. Com `aba`, só dessa.
    """
    service = _service(usuario)
    tabelas = _todas_tabelas(service, spreadsheet_id)
    if aba:
        tabelas = [(a, t) for a, t in tabelas if a == aba]

    return {
        "tabelas": [
            {
                "tabela_id": t.get("tableId"),
                "nome": t.get("name"),
                "aba": aba_titulo,
                "intervalo": _gridrange_para_a1(aba_titulo, t["range"]),
                "colunas": [
                    {"nome": c.get("columnName"), "tipo": c.get("columnType", "TEXT")}
                    for c in t.get("columnProperties", [])
                ],
            }
            for aba_titulo, t in tabelas
        ]
    }


def adicionar_linha_tabela(
    usuario: str, spreadsheet_id: str, tabela_id: str, valores: list[list[Any]]
) -> dict[str, Any]:
    """Acrescenta linha(s) ao FINAL de uma tabela nativa, de um jeito que
    realmente expande a tabela — o que adicionar linha à mão, digitando
    embaixo dela na interface, não faz (limitação conhecida do Sheets).

    Usa `AppendCellsRequest` com `tableId` em vez de `sheetId`: preenche a
    primeira linha livre dentro da tabela ou insere linha nova no fim dela.

    `valores`: lista de linhas (lista de listas), mesmo formato de
    `escrever_valores` — mesmo aviso sobre fórmula seguir o idioma da
    planilha, não uma sintaxe universal (ver docstring de `escrever_valores`).

    Depois de escrever, lê o intervalo atual da tabela de volta — confirma
    que ela realmente cresceu, não só que a chamada não deu erro. Se algum
    valor lido for erro de fórmula, o retorno traz `atencao_formula`.

    Args:
        tabela_id: obtido no retorno de `criar_tabela`, ou de `listar_tabelas`
            para uma tabela que já existia antes desta sessão (inclusive
            criada manualmente pela interface).
    """
    if not valores or not all(isinstance(linha, list) for linha in valores):
        raise EdicaoRecusada('"valores" precisa ser uma lista de linhas (lista de listas).')

    service = _service(usuario)

    # Precisa achar a tabela ANTES de escrever: apesar de o tableId bastar
    # conceitualmente, a API exige o sheetId junto no corpo do request —
    # omitido, o Google trata como 0 e falha com "No grid with id: 0" se a
    # aba não tiver esse id. Achado testando contra a API real, não estava
    # documentado dessa forma.
    def _localizar_tabela() -> tuple[dict[str, Any], str]:
        for aba_titulo, t in _todas_tabelas(service, spreadsheet_id):
            if t.get("tableId") == tabela_id:
                return t, aba_titulo
        raise EdicaoRecusada(
            f'Tabela "{tabela_id}" não encontrada nesta planilha. Use listar_tabelas para '
            "achar o tableId certo — inclusive de tabela criada manualmente pela interface."
        )

    tabela_antes, _ = _localizar_tabela()
    sheet_id = tabela_antes["range"]["sheetId"]

    rows = [
        {"values": [{"userEnteredValue": _valor_para_extended(v)} for v in linha]}
        for linha in valores
    ]
    try:
        service.spreadsheets().batchUpdate(
            spreadsheetId=spreadsheet_id,
            body={"requests": [{
                "appendCells": {
                    "sheetId": sheet_id, "tableId": tabela_id,
                    "rows": rows, "fields": "userEnteredValue",
                }
            }]},
        ).execute()
    except HttpError as exc:
        raise _traduzir_http(exc, spreadsheet_id) from exc

    tabela, aba_nome = _localizar_tabela()
    rng = tabela["range"]
    intervalo_atual = _gridrange_para_a1(aba_nome, rng)
    leitura = service.spreadsheets().values().get(
        spreadsheetId=spreadsheet_id, range=intervalo_atual, valueRenderOption="FORMATTED_VALUE"
    ).execute()

    resultado = {
        "tabela_id": tabela_id,
        "nome": tabela.get("name"),
        "linhas_adicionadas": len(valores),
        "intervalo_atual_da_tabela": intervalo_atual,
        "total_linhas_na_tabela": rng["endRowIndex"] - rng["startRowIndex"],
        "valores_atuais": leitura.get("values", []),
        "link": f"https://docs.google.com/spreadsheets/d/{spreadsheet_id}/edit",
    }
    aviso = _aviso_erro_formula(resultado["valores_atuais"])
    if aviso:
        resultado["atencao_formula"] = aviso
    return resultado
