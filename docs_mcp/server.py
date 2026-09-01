"""
Servidor MCP de edição de Google Docs para a Example Workspace.

Existe por uma lacuna do conector nativo do Google Drive do Claude: ele busca,
lê e cria arquivos, mas não tem nenhuma ferramenta de update — não dá para
alterar um documento que já existe. Este MCP acrescenta só isso.

Divisão de trabalho, de propósito:
    - Buscar e ler o documento  -> conector nativo do Drive (o account owner já usa)
    - Editar                    -> este MCP
Por isso não há tool de busca aqui. O `documento_id` chega da busca do conector.

Tools de Google Docs:
    - editar_texto           (substituições de trecho, tudo ou nada)
    - inserir_texto          (acrescenta texto novo, ancorado num trecho existente)
    - alterar_valor          (troca algarismo E extenso na mesma operação)
    - remover_linhas_vazias  (colapsa linha em branco sobrando)
    - formatar_texto         (negrito, itálico, sublinhado, marca-texto)

Tools de Google Sheets:
    - ler_valores           (grade com endereço A1 exato de cada célula)
    - escrever_valores      (escreve por coordenada, atômico, lê de volta)
    - criar_tabela          (converte intervalo em tabela nativa)
    - listar_tabelas        (acha o tableId de tabela existente, inclusive criada manualmente)
    - adicionar_linha_tabela (linha que EXPANDE a tabela de verdade)
    - formatar_celulas      (negrito, itálico, tamanho, cor de fonte/preenchimento)

Tools de Google Drive (qualquer arquivo, não só Doc/Sheet):
    - compartilhar_arquivo
    - renomear_mover_arquivo
    - comentar_arquivo
    - mover_arquivo_para_lixeira (recuperável ~30 dias; exige confirmar=true)

Os três domínios compartilham a mesma autorização (ver google_docs.SCOPES) —
um único fluxo de OAuth. Drive precisou de escopo `drive` completo, mais
amplo que `documents`/`spreadsheets` — ver o docstring de drive.py.

Execução local (stdio):
    python -m docs_mcp.server
Execução remota (Streamable HTTP, Cloud Run — detectado por K_SERVICE):
    PORT=8080 python -m docs_mcp.server
"""

from __future__ import annotations

import json
import os
import re
from typing import Any

from mcp.server.fastmcp import FastMCP

from . import drive, google_docs, oauth, sheets, valor

_ON_CLOUD_RUN = bool(os.environ.get("K_SERVICE"))
_TRANSPORT = (
    "streamable-http"
    if _ON_CLOUD_RUN or os.environ.get("MCP_TRANSPORT") == "streamable-http"
    else "stdio"
)

# host="0.0.0.0": sem isso o FastMCP liga a proteção de DNS rebinding restrita a
# localhost e a própria URL pública do Cloud Run passa a levar 421.
_FASTMCP_KWARGS: dict[str, Any] = {"host": "0.0.0.0", "port": int(os.environ.get("PORT", 8080))}

if _TRANSPORT == "streamable-http":
    from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions

    _public_url = os.environ["MCP_PUBLIC_URL"]
    _FASTMCP_KWARGS["auth_server_provider"] = oauth.DocsOAuthProvider()
    _FASTMCP_KWARGS["auth"] = AuthSettings(
        issuer_url=_public_url,
        resource_server_url=_public_url,
        client_registration_options=ClientRegistrationOptions(enabled=True),
    )

mcp = FastMCP("google-workspace-mcp", **_FASTMCP_KWARGS)


def _resposta(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2)


def _erro(mensagem: str, **extra: Any) -> str:
    return _resposta({"sucesso": False, "erro": mensagem, "documento_inalterado": True, **extra})


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------

@mcp.tool()
def editar_texto(documento_id: str, substituicoes: list[dict[str, str]]) -> str:
    """Altera trechos de texto de um Google Doc já existente. Use para corrigir
    ou atualizar um parecer que já foi gerado e subiu para o Drive.

    Antes de chamar, LEIA o documento (conector do Google Drive) e copie os
    trechos exatamente como estão lá, incluindo pontuação e acentos.

    Cada trecho precisa ser único no documento. Se for uma palavra ou número que
    se repete, inclua o texto ao redor até ficar único — por exemplo, prefira
    "honorários de 4% sob o valor" a apenas "4%". Se algum trecho não aparecer
    exatamente uma vez, NADA é alterado e o retorno diz quais foram e quantas
    ocorrências tinham. Nesse caso reformule com mais contexto e tente de novo.

    Para mudar o valor da avaliação, use `alterar_valor`: ele acerta o algarismo
    e o extenso juntos, o que esta ferramenta não faz.

    Args:
        documento_id: ID do Google Doc, obtido na busca do conector do Drive.
            Só funciona em Documentos Google, não em .docx nem PDF.
        substituicoes: Lista de objetos {"de": "...", "para": "..."}. Todas são
            aplicadas juntas ou nenhuma é.
    """
    try:
        pares = [(str(s["de"]), str(s["para"])) for s in substituicoes]
    except (KeyError, TypeError):
        return _erro('Cada substituição precisa ter as chaves "de" e "para".')

    try:
        resultado = google_docs.substituir(oauth.usuario_atual(), documento_id, pares)
    except google_docs.EdicaoRecusada as exc:
        return _erro(str(exc))
    except google_docs.DocsAuthError as exc:
        return _erro(str(exc), precisa_autorizar=True)

    return _resposta({"sucesso": True, **resultado})


@mcp.tool()
def inserir_texto(
    documento_id: str,
    ancora: str,
    texto: str,
    posicao: str = "depois",
) -> str:
    """Acrescenta texto novo a um Google Doc já existente, sem apagar nada.

    Use quando o pedido é para ADICIONAR conteúdo que ainda não existe no
    documento (ex.: "acrescenta os links dos concorrentes que faltaram" ou
    "inclui mais um item na lista de honorários") — `editar_texto` só troca um
    trecho por outro, não serve para inserir algo novo. NUNCA gere um
    documento novo para resolver um pedido de acréscimo num Doc que o usuário
    já apontou: se não houver texto para ancorar a inserção, peça mais
    contexto ou releia o documento, mas edite o original.

    Antes de chamar, LEIA o documento (conector do Google Drive) e escolha um
    trecho já existente e único como `ancora` — a inserção acontece bem antes
    ou bem depois dele.

    `posicao`: "depois" (padrão, insere logo após o fim da âncora) ou "antes"
    (insere logo antes do início dela).

    Para abrir um parágrafo novo (em vez de emendar no fim da âncora), inclua
    a quebra de linha em `texto` — comece com "\\n" ao inserir depois de um
    parágrafo, ou termine com "\\n" ao inserir antes de um.

    Args:
        documento_id: ID do Google Doc, obtido na busca do conector do Drive.
            Só funciona em Documentos Google, não em .docx nem PDF.
        ancora: Trecho exato já existente no documento, único no corpo. A
            inserção acontece em relação a ele.
        texto: O texto novo a inserir.
        posicao: "depois" ou "antes" da âncora.
    """
    try:
        resultado = google_docs.inserir(oauth.usuario_atual(), documento_id, ancora, texto, posicao)
    except google_docs.EdicaoRecusada as exc:
        return _erro(str(exc))
    except google_docs.DocsAuthError as exc:
        return _erro(str(exc), precisa_autorizar=True)
    return _resposta({"sucesso": True, **resultado})


@mcp.tool()
def remover_linhas_vazias(documento_id: str, maximo_consecutivas: int = 1) -> str:
    """Remove linhas em branco sobrando no documento, deixando no máximo
    `maximo_consecutivas` seguidas.

    Use depois de apagar itens de lista ou parágrafos com `editar_texto`:
    esvaziar o texto de um parágrafo não apaga o parágrafo, e a linha em branco
    fica. Substituição de texto não alcança isso — esta ferramenta usa outra
    operação da API, que trabalha por posição.

    O padrão 1 preserva o espaçamento entre seções, que no parecer é
    intencional, e tira só o excedente. Parágrafos com imagem nunca são
    removidos, mesmo sem texto.

    Args:
        documento_id: ID do Google Doc, obtido na busca do conector do Drive.
        maximo_consecutivas: Quantas linhas em branco seguidas podem ficar.
            Use 0 para não deixar nenhuma — cuidado, isso gruda as seções.
    """
    try:
        resultado = google_docs.remover_linhas_vazias(
            oauth.usuario_atual(), documento_id, maximo_consecutivas
        )
    except google_docs.EdicaoRecusada as exc:
        return _erro(str(exc))
    except google_docs.DocsAuthError as exc:
        return _erro(str(exc), precisa_autorizar=True)
    return _resposta({"sucesso": True, **resultado})


@mcp.tool()
def formatar_texto(
    documento_id: str,
    trecho: str,
    negrito: bool | None = None,
    italico: bool | None = None,
    sublinhado: bool | None = None,
    tachado: bool | None = None,
    marca_texto: str | None = None,
    cor_fonte: str | None = None,
    tamanho_fonte: int | None = None,
    link: str | None = None,
) -> str:
    """Aplica ou remove formatação num trecho do documento: negrito, itálico,
    sublinhado, tachado, marca-texto (destaque colorido), cor da fonte,
    tamanho da fonte e/ou hiperlink. Use para revisão de contrato ("marca de
    amarelo esse trecho"), para destacar um dado importante em cor, ou para
    transformar um texto (por exemplo um link de imóvel concorrente que
    acabou de ser inserido) em hiperlink de verdade.

    Cada parâmetro deixado de fora não é alterado.
      - negrito, italico, sublinhado, tachado: True liga, False desliga.
      - marca_texto: nome de cor de destaque — "amarelo", "verde", "azul",
        "rosa", "laranja" ou "cinza" — ou "nenhuma" para remover.
      - cor_fonte: nome de cor sólida — "preto", "branco", "cinza",
        "vermelho", "verde", "azul", "amarelo", "laranja", "rosa", "roxo" —
        ou hex "#RRGGBB". "nenhuma" volta à cor padrão do texto.
      - tamanho_fonte: tamanho em pontos (inteiro maior que zero).
      - link: URL para transformar o trecho em hiperlink (não muda o texto
        visível, só o destino). "nenhum" remove um link já aplicado.

    O trecho precisa ser único no CORPO do documento — cabeçalho e rodapé não
    são suportados. Se aparecer zero ou mais de uma vez, nada é alterado;
    reformule com mais contexto ao redor, igual a `editar_texto`.

    Para formatar ou linkar um texto NOVO que você acabou de inserir, primeiro
    insira com `inserir_texto` e só depois formate — são operações separadas
    na API, não dá para inserir já formatado numa chamada só.

    Args:
        documento_id: ID do Google Doc, obtido na busca do conector do Drive.
        trecho: O texto exato a formatar, como aparece no documento.
        negrito: True liga, False desliga, ausente não mexe.
        italico: True liga, False desliga, ausente não mexe.
        sublinhado: True liga, False desliga, ausente não mexe.
        tachado: True liga, False desliga, ausente não mexe.
        marca_texto: Nome da cor de destaque, ou "nenhuma" para remover.
        cor_fonte: Nome de cor sólida ou hex, ou "nenhuma" para remover.
        tamanho_fonte: Tamanho em pontos, ausente não mexe.
        link: URL de destino, ou "nenhum" para remover um link existente.
    """
    if all(v is None for v in
           (negrito, italico, sublinhado, tachado, marca_texto, cor_fonte, tamanho_fonte, link)):
        return _erro(
            "Informe ao menos um: negrito, italico, sublinhado, tachado, "
            "marca_texto, cor_fonte, tamanho_fonte ou link."
        )
    try:
        resultado = google_docs.formatar(
            oauth.usuario_atual(), documento_id, trecho,
            negrito=negrito, italico=italico, sublinhado=sublinhado, tachado=tachado,
            marca_texto=marca_texto, cor_fonte=cor_fonte, tamanho_fonte=tamanho_fonte, link=link,
        )
    except google_docs.EdicaoRecusada as exc:
        return _erro(str(exc))
    except google_docs.DocsAuthError as exc:
        return _erro(str(exc), precisa_autorizar=True)
    return _resposta({"sucesso": True, **resultado})


# "R$ 385.000,00 (trezentos e oitenta e cinco mil reais)" — algarismo seguido do
# extenso entre parênteses, que é como o gerador escreve a Conclusão.
_VALOR_COM_EXTENSO = re.compile(r"R\$\s*[\d.]+,\d{2}\s*\([^)]*reais?\)", re.IGNORECASE)


@mcp.tool()
def alterar_valor(documento_id: str, novo_valor: str) -> str:
    """Altera o valor da avaliação de um parecer, corrigindo o algarismo e o
    valor por extenso na mesma operação.

    Use sempre esta ferramenta para mexer no valor, nunca `editar_texto`. No
    documento o valor aparece como "R$ 385.000,00 (trezentos e oitenta e cinco
    mil reais)"; trocar só o algarismo deixaria o parecer se contradizendo no
    campo que define a avaliação.

    O valor é informação do corretor responsável, nunca calculado ou estimado.

    Args:
        documento_id: ID do Google Doc, obtido na busca do conector do Drive.
        novo_valor: Em algarismos, "R$ 700.000,00" ou "700000". Não aceita
            "700 mil" nem valor escrito por extenso — se o usuário disser
            assim, converta para algarismos antes de chamar.
    """
    try:
        formatado = valor.formatar(novo_valor)
        extenso = valor.por_extenso(novo_valor)
    except valor.ValorInvalido as exc:
        return _erro(str(exc))

    usuario = oauth.usuario_atual()
    try:
        _titulo, texto, _rev = google_docs.ler(usuario, documento_id)
    except google_docs.EdicaoRecusada as exc:
        return _erro(str(exc))
    except google_docs.DocsAuthError as exc:
        return _erro(str(exc), precisa_autorizar=True)

    encontrados = _VALOR_COM_EXTENSO.findall(texto)
    if len(encontrados) != 1:
        return _erro(
            f"Esperava encontrar exatamente um valor no formato "
            f'"R$ 000.000,00 (por extenso)" e encontrei {len(encontrados)}. '
            "Nada foi alterado.",
            encontrados=encontrados,
            sugestao=(
                "Se o documento tem mais de um valor nesse formato, ou se o valor foi "
                "editado à mão e saiu do padrão, use editar_texto com o trecho exato."
            ),
        )

    novo_trecho = f"{formatado} ({extenso})"
    if encontrados[0] == novo_trecho:
        return _erro(f"O valor já é {novo_trecho}. Nada a alterar.")

    try:
        resultado = google_docs.substituir(
            usuario, documento_id, [(encontrados[0], novo_trecho)]
        )
    except google_docs.EdicaoRecusada as exc:
        return _erro(str(exc))

    return _resposta({
        "sucesso": True,
        "valor_anterior": encontrados[0],
        "valor_novo": novo_trecho,
        **resultado,
    })


# ---------------------------------------------------------------------------
# Tools de Google Sheets
# ---------------------------------------------------------------------------

@mcp.tool()
def ler_valores(spreadsheet_id: str, intervalo: str | None = None) -> str:
    """Lê os valores de uma Planilha Google com o endereço A1 exato de cada
    célula. Use antes de `escrever_valores`: o conector nativo do Drive lê
    planilha como texto solto, sem coordenada nenhuma, e não dá pra saber em
    qual célula escrever sem isso.

    Sem `intervalo`, lê TODAS as abas da planilha inteira. Com `intervalo` em
    notação A1 (ex.: "Página1!B2:D10", ou só "Página1" para a aba inteira),
    lê só aquele trecho.

    O retorno traz, por aba, `valores` (lista de linhas, cada linha uma lista
    de células, na ordem das colunas) e o `intervalo` real devolvido pelo
    Google. A primeira linha do array é a primeira linha do intervalo lido, e
    a primeira célula é a primeira coluna — combine com `intervalo` para
    montar o endereço A1 exato de uma célula específica antes de escrever
    nela.

    Args:
        spreadsheet_id: ID da planilha, obtido na busca do conector do Drive.
        intervalo: Notação A1, opcional. Sem isso, lê tudo.
    """
    try:
        resultado = sheets.ler_valores(oauth.usuario_atual(), spreadsheet_id, intervalo)
    except google_docs.EdicaoRecusada as exc:
        return _erro(str(exc))
    except google_docs.DocsAuthError as exc:
        return _erro(str(exc), precisa_autorizar=True)
    return _resposta({"sucesso": True, **resultado})


@mcp.tool()
def escrever_valores(spreadsheet_id: str, atualizacoes: list[dict[str, Any]]) -> str:
    """Escreve valores em uma ou mais faixas de células de uma Planilha
    Google, tudo numa operação atômica.

    Cada atualização é `{"intervalo": "<notação A1>", "valores": [[...]]}` —
    `valores` é uma lista de linhas, cada linha uma lista de células, no mesmo
    formato que `ler_valores` devolve. Os valores são interpretados como se
    alguém tivesse digitado na planilha: números, datas, porcentagens e
    fórmulas começando com "=" são reconhecidos automaticamente, não viram
    texto literal.

    Fórmula segue o IDIOMA da planilha, não uma sintaxe universal — numa
    planilha em PT-BR use vírgula decimal e ponto e vírgula como separador
    de argumento ("=SOMA(A1;A2)", "=90,5*1,1"), não o padrão internacional
    com ponto. Se a leitura de confirmação encontrar erro de fórmula, o
    retorno traz `atencao_formula` — confira antes de dar por concluído.

    Diferente de `editar_texto` (que busca por conteúdo porque um Doc é um
    fluxo de texto contínuo), aqui a escrita é por COORDENADA exata — leia
    com `ler_valores` primeiro para achar o endereço certo, principalmente se
    o pedido veio descrito por conteúdo ("muda o preço da certidão do TJDFT")
    em vez de por célula.

    O retorno inclui o que ficou gravado em cada intervalo, lido de volta da
    planilha depois da escrita — confira isso antes de dar a tarefa como
    concluída, é a garantia que substitui a checagem de unicidade que
    `editar_texto` faz (em planilha, o mesmo valor repetir em várias linhas é
    normal, não indício de erro).

    Args:
        spreadsheet_id: ID da planilha, obtido na busca do conector do Drive.
        atualizacoes: Lista de {"intervalo": str, "valores": list[list]}.
    """
    if not all(isinstance(a, dict) and "intervalo" in a and "valores" in a for a in atualizacoes):
        return _erro('Cada atualização precisa ter "intervalo" (texto) e "valores" (lista de listas).')

    try:
        resultado = sheets.escrever_valores(oauth.usuario_atual(), spreadsheet_id, atualizacoes)
    except google_docs.EdicaoRecusada as exc:
        return _erro(str(exc))
    except google_docs.DocsAuthError as exc:
        return _erro(str(exc), precisa_autorizar=True)
    return _resposta({"sucesso": True, **resultado})


@mcp.tool()
def criar_tabela(
    spreadsheet_id: str,
    intervalo: str,
    nome: str,
    colunas: list[dict[str, Any] | None] | None = None,
) -> str:
    """Converte um intervalo em tabela nativa do Google Sheets — o "Converter
    para tabela" do menu, feito por API. Dá filtro, ordenação e (se pedido)
    validação de dropdown por coluna, sem precisar configurar cada um à mão.

    `intervalo`: precisa incluir a linha de cabeçalho e ser fechado nas
    quatro pontas — "Página1!A1:E10", nunca coluna ou linha inteira
    ("Página1!A:E"), porque a tabela precisa saber onde termina.

    `colunas`: opcional, mesma ordem esquerda→direita do intervalo. Omita
    (ou passe null em cada posição) para o Sheets decidir o tipo sozinho a
    partir dos dados existentes. Para forçar um tipo específico:
    `{"nome": "Valor", "tipo": "moeda"}`. Tipos aceitos: texto, numero, moeda,
    porcentagem, data, hora, data_hora, sim_nao, dropdown — para dropdown,
    inclua `"opcoes": ["Pendente", "Pago", ...]`.

    Depois de criada, use `adicionar_linha_tabela` para acrescentar linhas —
    NÃO peça para o usuário digitar embaixo da tabela na interface, o Sheets
    não expande a tabela sozinho nesse caso (limitação conhecida do produto).

    Args:
        spreadsheet_id: ID da planilha, obtido na busca do conector do Drive.
        intervalo: Notação A1 fechada, incluindo o cabeçalho.
        nome: Nome da tabela.
        colunas: Lista de definições de coluna, ou omita para automático.
    """
    try:
        resultado = sheets.criar_tabela(oauth.usuario_atual(), spreadsheet_id, intervalo, nome, colunas)
    except google_docs.EdicaoRecusada as exc:
        return _erro(str(exc))
    except google_docs.DocsAuthError as exc:
        return _erro(str(exc), precisa_autorizar=True)
    return _resposta({"sucesso": True, **resultado})


@mcp.tool()
def listar_tabelas(spreadsheet_id: str, aba: str | None = None) -> str:
    """Lista as tabelas nativas já existentes na planilha, com o `tableId` de
    cada uma — inclusive tabela criada manualmente pela interface
    ("Converter para tabela" do menu), que não tem ID disponível em nenhum
    outro lugar.

    Use SEMPRE antes de `adicionar_linha_tabela` quando a tabela não foi
    criada nesta conversa por `criar_tabela` — sem o tableId certo, aquela
    ferramenta recusa. Não adivinhe nem invente um tableId.

    Args:
        spreadsheet_id: ID da planilha, obtido na busca do conector do Drive.
        aba: Nome da aba, opcional. Sem isso, lista de todas as abas.
    """
    try:
        resultado = sheets.listar_tabelas(oauth.usuario_atual(), spreadsheet_id, aba)
    except google_docs.EdicaoRecusada as exc:
        return _erro(str(exc))
    except google_docs.DocsAuthError as exc:
        return _erro(str(exc), precisa_autorizar=True)
    return _resposta({"sucesso": True, **resultado})


@mcp.tool()
def adicionar_linha_tabela(spreadsheet_id: str, tabela_id: str, valores: list[list[Any]]) -> str:
    """Acrescenta linha(s) ao final de uma tabela nativa do Sheets, expandindo
    a tabela de verdade — diferente de digitar embaixo dela na interface, que
    NÃO expande (limitação conhecida do Sheets, não bug desta ferramenta).

    Use esta ferramenta sempre que o pedido for "acrescenta uma linha na
    tabela X", em vez de `escrever_valores` — aquela escreve na célula que
    você mandar, mas não sabe que existe uma tabela ali nem a expande.

    `valores`: lista de linhas (lista de listas), mesmo formato de
    `escrever_valores`. Números e booleanos viram os tipos certos
    automaticamente; texto começando com "=" vira fórmula.

    O retorno inclui o intervalo atual da tabela depois do acréscimo — confira
    que ela realmente cresceu antes de dar a tarefa como concluída. Se algum
    valor lido de volta for erro de fórmula (sintaxe do idioma errado — ver
    `escrever_valores`), o retorno traz `atencao_formula`.

    Args:
        spreadsheet_id: ID da planilha, obtido na busca do conector do Drive.
        tabela_id: ID da tabela — vem do retorno de `criar_tabela`, ou leia a
            planilha para descobrir o de uma tabela que já existia antes.
        valores: Lista de linhas a acrescentar.
    """
    try:
        resultado = sheets.adicionar_linha_tabela(oauth.usuario_atual(), spreadsheet_id, tabela_id, valores)
    except google_docs.EdicaoRecusada as exc:
        return _erro(str(exc))
    except google_docs.DocsAuthError as exc:
        return _erro(str(exc), precisa_autorizar=True)
    return _resposta({"sucesso": True, **resultado})


@mcp.tool()
def formatar_celulas(
    spreadsheet_id: str,
    intervalo: str,
    negrito: bool | None = None,
    italico: bool | None = None,
    tamanho_fonte: int | None = None,
    cor_fonte: str | None = None,
    cor_preenchimento: str | None = None,
) -> str:
    """Aplica negrito, itálico, tamanho de fonte e/ou cor (da fonte e/ou do
    preenchimento da célula) num intervalo do Google Sheets. Equivalente
    Sheets do `formatar_texto` de Docs — mas por COORDENADA, não busca de
    texto: célula é endereço, não conteúdo único a localizar.

    `intervalo`: retângulo fechado ou célula única, ex.: "Página1!A1:B1" ou
    "Página1!C3". Coluna ou linha inteira ainda não é suportado.

    Cada parâmetro deixado de fora não é alterado. `cor_fonte` e
    `cor_preenchimento` aceitam um nome — "preto", "branco", "cinza",
    "vermelho", "verde", "azul", "amarelo", "laranja", "rosa", "roxo" — ou
    hex "#RRGGBB".

    Args:
        spreadsheet_id: ID da planilha, obtido na busca do conector do Drive.
        intervalo: Notação A1 fechada (retângulo ou célula única).
        negrito: True liga, False desliga, ausente não mexe.
        italico: True liga, False desliga, ausente não mexe.
        tamanho_fonte: Tamanho em pontos, ausente não mexe.
        cor_fonte: Nome de cor ou hex, ausente não mexe.
        cor_preenchimento: Nome de cor ou hex, ausente não mexe.
    """
    if all(v is None for v in (negrito, italico, tamanho_fonte, cor_fonte, cor_preenchimento)):
        return _erro("Informe ao menos um: negrito, italico, tamanho_fonte, cor_fonte ou cor_preenchimento.")
    try:
        resultado = sheets.formatar_celulas(
            oauth.usuario_atual(), spreadsheet_id, intervalo,
            negrito=negrito, italico=italico, tamanho_fonte=tamanho_fonte,
            cor_fonte=cor_fonte, cor_preenchimento=cor_preenchimento,
        )
    except google_docs.EdicaoRecusada as exc:
        return _erro(str(exc))
    except google_docs.DocsAuthError as exc:
        return _erro(str(exc), precisa_autorizar=True)
    return _resposta({"sucesso": True, **resultado})


# ---------------------------------------------------------------------------
# Tools de Google Drive — valem para qualquer arquivo, não só Doc/Sheet
# ---------------------------------------------------------------------------

@mcp.tool()
def compartilhar_arquivo(
    file_id: str,
    email: str,
    papel: str = "leitor",
    mensagem: str | None = None,
    notificar: bool = True,
) -> str:
    """Dá acesso a um arquivo do Drive (Doc, Sheet, PDF, o que for) para um
    e-mail. Use depois de gerar um documento para compartilhar com o cliente
    ou outro corretor, sem precisar fazer isso manualmente no Drive.

    `papel`: "leitor" (padrão — pode ver, não editar; é o certo para entregar
    um documento pronto), "comentarista" (pode comentar, não editar) ou
    "editor" (pode alterar).

    Se a pessoa já tiver esse papel ou um mais alto, não duplica — só informa
    o que já havia.

    Args:
        file_id: ID do arquivo, obtido na busca do conector do Drive.
        email: E-mail de quem vai receber acesso.
        papel: leitor, comentarista ou editor.
        mensagem: Texto opcional que vai no e-mail de notificação.
        notificar: Se o Google manda e-mail avisando. Padrão sim.
    """
    try:
        resultado = drive.compartilhar(
            oauth.usuario_atual(), file_id, email, papel=papel, mensagem=mensagem, notificar=notificar
        )
    except google_docs.EdicaoRecusada as exc:
        return _erro(str(exc))
    except google_docs.DocsAuthError as exc:
        return _erro(str(exc), precisa_autorizar=True)
    return _resposta({"sucesso": True, **resultado})


@mcp.tool()
def renomear_mover_arquivo(
    file_id: str,
    novo_nome: str | None = None,
    nova_pasta_id: str | None = None,
) -> str:
    """Renomeia e/ou move um arquivo do Drive para outra pasta. Informe pelo
    menos um dos dois parâmetros.

    Útil para corrigir nome genérico que uma conversão automática deixou
    (ex.: uma planilha importada de CSV pode sair com o nome "Untitled"), ou
    para organizar a saída de uma conversa dentro da pasta certa do cliente.

    Args:
        file_id: ID do arquivo, obtido na busca do conector do Drive.
        novo_nome: Novo nome do arquivo, opcional.
        nova_pasta_id: ID da pasta de destino, opcional. O arquivo sai de
            onde estava e entra só nesta pasta — não fica duplicado nas duas.
    """
    try:
        resultado = drive.renomear_mover(oauth.usuario_atual(), file_id, novo_nome, nova_pasta_id)
    except google_docs.EdicaoRecusada as exc:
        return _erro(str(exc))
    except google_docs.DocsAuthError as exc:
        return _erro(str(exc), precisa_autorizar=True)
    return _resposta({"sucesso": True, **resultado})


@mcp.tool()
def comentar_arquivo(
    file_id: str,
    texto: str = "",
    trecho_ancora: str | None = None,
    responder_a: str | None = None,
    resolver: bool = False,
) -> str:
    """Cria um comentário num Doc/Sheet/arquivo do Drive, responde a um
    comentário existente, ou resolve uma thread.

    Comentários criados por API podem aparecer como NÃO ANCORADOS na tela do
    Google Docs/Sheets — limitação documentada do Google, não bug. Por isso,
    ao criar um comentário novo (não resposta), inclua `trecho_ancora` com o
    texto exato do documento a que ele se refere, sempre que houver um trecho
    específico — sem isso, quem ler o comentário não sabe a que parte do
    documento ele aponta.

    Para responder ou resolver um comentário existente, passe `responder_a`
    com o ID dele (a leitura de comentários já é feita pelo conector nativo
    do Drive, com `includeComments=true`).

    Args:
        file_id: ID do arquivo, obtido na busca do conector do Drive.
        texto: Texto do comentário ou da resposta.
        trecho_ancora: Texto exato do documento que o comentário aponta.
            Só faz sentido ao criar um comentário novo, não numa resposta.
        responder_a: ID do comentário existente, se for resposta ou resolução.
        resolver: Marca a thread como resolvida.
    """
    try:
        resultado = drive.comentar(
            oauth.usuario_atual(), file_id, texto,
            trecho_ancora=trecho_ancora, responder_a=responder_a, resolver=resolver,
        )
    except google_docs.EdicaoRecusada as exc:
        return _erro(str(exc))
    except google_docs.DocsAuthError as exc:
        return _erro(str(exc), precisa_autorizar=True)
    return _resposta({"sucesso": True, **resultado})


@mcp.tool()
def mover_arquivo_para_lixeira(file_id: str, confirmar: bool = False) -> str:
    """Move um arquivo do Drive para a lixeira — recuperável por cerca de 30
    dias, NÃO é exclusão permanente.

    `confirmar` precisa ser explicitamente `true`. Sem isso, recusa e nada é
    movido. SEMPRE confirme com o usuário antes de chamar esta ferramenta com
    confirmar=true — não infira que "apaga esse rascunho" ou frases parecidas
    já autorizam a ação sem uma confirmação explícita da pessoa.

    Args:
        file_id: ID do arquivo, obtido na busca do conector do Drive.
        confirmar: Precisa ser true. Existe para forçar uma decisão
            deliberada, não uma inferência.
    """
    try:
        resultado = drive.mover_para_lixeira(oauth.usuario_atual(), file_id, confirmar=confirmar)
    except google_docs.EdicaoRecusada as exc:
        return _erro(str(exc))
    except google_docs.DocsAuthError as exc:
        return _erro(str(exc), precisa_autorizar=True)
    return _resposta({"sucesso": True, **resultado})


# ---------------------------------------------------------------------------
# Rotas de autorização do Google (acionadas por humano no navegador, não pelo
# Claude — por isso ficam fora do RequireAuthMiddleware, com proteção própria
# via DOCS_SETUP_KEY). Registradas como custom_route para ficarem dentro do app
# do FastMCP e preservarem o lifespan do SDK.
# ---------------------------------------------------------------------------

if _TRANSPORT == "streamable-http":

    @mcp.custom_route("/docs/oauth/start", methods=["GET"])
    async def _docs_oauth_start(request):
        from starlette.responses import PlainTextResponse, RedirectResponse

        usuario = request.query_params.get("usuario", "")
        if not usuario:
            return PlainTextResponse(
                "Faltou o parâmetro 'usuario' (ex.: ?usuario=rafael).", status_code=400
            )
        try:
            url = google_docs.build_authorization_url(request.query_params.get("key", ""), usuario)
        except google_docs.DocsAuthError as exc:
            return PlainTextResponse(str(exc), status_code=401)
        return RedirectResponse(url)

    @mcp.custom_route("/docs/oauth/callback", methods=["GET"])
    async def _docs_oauth_callback(request):
        from starlette.responses import HTMLResponse, PlainTextResponse

        code = request.query_params.get("code")
        if not code:
            return PlainTextResponse("Faltou o parâmetro 'code'.", status_code=400)
        try:
            usuario, _ = google_docs.exchange_code(code, request.query_params.get("state", ""))
        except google_docs.DocsAuthError as exc:
            return PlainTextResponse(str(exc), status_code=400)
        return HTMLResponse(
            f"<h1>Google Docs de '{usuario}' conectado com sucesso.</h1><p>Pode fechar esta aba.</p>"
        )

    _CONSENT_FORM = """<!doctype html>
<html><head><meta charset="utf-8"><title>Google Workspace MCP</title>
<style>body{{font-family:sans-serif;max-width:420px;margin:80px auto;padding:0 16px}}
label{{display:block;margin:16px 0 4px}} select,input{{width:100%;padding:8px;font-size:1rem}}
button{{margin-top:24px;padding:10px 20px;font-size:1rem}} .erro{{color:#b00020}}</style>
</head><body>
<h2>Google Workspace MCP</h2>
<p>O Claude está pedindo autorização para editar seus Documentos Google.</p>
{erro}
<form method="post">
<input type="hidden" name="pending" value="{pending}">
<label for="usuario">Quem é você?</label>
<select name="usuario" id="usuario">{opcoes}</select>
<label for="senha">Senha</label>
<input type="password" name="senha" id="senha" autofocus>
<button type="submit">Autorizar</button>
</form>
</body></html>"""

    @mcp.custom_route("/consent", methods=["GET"])
    async def _consent_form(request):
        from starlette.responses import HTMLResponse, PlainTextResponse

        pending = request.query_params.get("pending", "")
        if oauth.decodificar_pending(pending) is None:
            return PlainTextResponse(
                "Link expirado ou inválido. Peça pro Claude tentar conectar de novo.",
                status_code=400,
            )
        opcoes = "".join(f'<option value="{u}">{u}</option>' for u in oauth.usuarios_disponiveis())
        return HTMLResponse(_CONSENT_FORM.format(erro="", pending=pending, opcoes=opcoes))

    @mcp.custom_route("/consent", methods=["POST"])
    async def _consent_submit(request):
        from mcp.server.auth.provider import construct_redirect_uri
        from starlette.responses import HTMLResponse, PlainTextResponse, RedirectResponse

        form = await request.form()
        pending = str(form.get("pending", ""))
        usuario = str(form.get("usuario", ""))
        senha = str(form.get("senha", ""))

        pending_data = oauth.decodificar_pending(pending)
        if pending_data is None:
            return PlainTextResponse(
                "Link expirado ou inválido. Peça pro Claude tentar conectar de novo.",
                status_code=400,
            )

        if not oauth.verificar_senha(usuario, senha):
            opcoes = "".join(
                f'<option value="{u}"{" selected" if u == usuario else ""}>{u}</option>'
                for u in oauth.usuarios_disponiveis()
            )
            return HTMLResponse(
                _CONSENT_FORM.format(
                    erro='<p class="erro">Senha incorreta. Tente de novo.</p>',
                    pending=pending, opcoes=opcoes,
                ),
                status_code=401,
            )

        code = oauth.gerar_authorization_code(pending_data, usuario)
        return RedirectResponse(
            construct_redirect_uri(
                pending_data["redirect_uri"], code=code, state=pending_data["state"]
            ),
            status_code=302,
        )


def main() -> None:
    if _TRANSPORT == "streamable-http":
        import uvicorn

        uvicorn.run(mcp.streamable_http_app(), host="0.0.0.0", port=int(os.environ.get("PORT", 8080)))
    else:
        mcp.run()


if __name__ == "__main__":
    main()
