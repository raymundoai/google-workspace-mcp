"""
Valor por extenso, derivado do algarismo.

Porte do `valorPorExtenso` de `../parecer-opinativo/parecer.js`. Existe nos dois
lugares pelo mesmo motivo: divergência entre "R$ 385.000,00" e o extenso entre
parênteses é erro grave num parecer de valor, e em documento comercial costuma
prevalecer o extenso. O gerador garante isso na emissão; aqui garante na edição.

Os dois precisam concordar. Ao mexer em um, rodar os testes do outro.
"""

from __future__ import annotations

import re

_UNI = ["", "um", "dois", "três", "quatro", "cinco", "seis", "sete", "oito", "nove"]
_DEZ_A_DEZENOVE = [
    "dez", "onze", "doze", "treze", "quatorze",
    "quinze", "dezesseis", "dezessete", "dezoito", "dezenove",
]
_DEZ = ["", "", "vinte", "trinta", "quarenta", "cinquenta", "sessenta", "setenta", "oitenta", "noventa"]
_CEM = [
    "", "cento", "duzentos", "trezentos", "quatrocentos",
    "quinhentos", "seiscentos", "setecentos", "oitocentos", "novecentos",
]

_ESCALAS = ((1_000_000_000, "bilhão", "bilhões"), (1_000_000, "milhão", "milhões"), (1_000, "mil", "mil"))


class ValorInvalido(ValueError):
    """O texto informado não representa um valor monetário utilizável."""


def _ate_999(n: int) -> str:
    if n == 100:
        return "cem"
    centena, resto = divmod(n, 100)
    partes: list[str] = []
    if centena:
        partes.append(_CEM[centena])
    if 10 <= resto < 20:
        partes.append(_DEZ_A_DEZENOVE[resto - 10])
    else:
        dezena, unidade = divmod(resto, 10)
        dz = [p for p in (_DEZ[dezena] if dezena else "", _UNI[unidade] if unidade else "") if p]
        if dz:
            partes.append(" e ".join(dz))
    return " e ".join(partes)


def inteiro_por_extenso(n: int) -> str:
    if n == 0:
        return "zero"

    grupos: list[tuple[str, int]] = []  # (texto, valor) — o valor guia o conectivo
    resto = n
    for divisor, singular, plural in _ESCALAS:
        quociente, resto = divmod(resto, divisor)
        if not quociente:
            continue
        nome = singular if quociente == 1 else plural
        texto = "mil" if (singular == "mil" and quociente == 1) else f"{_ate_999(quociente)} {nome}"
        grupos.append((texto, quociente))
    if resto:
        grupos.append((_ate_999(resto), resto))

    if len(grupos) == 1:
        return grupos[0][0]

    # Antes do último grupo: "e" se ele for menor que cem ou centena redonda;
    # vírgula caso contrário. "um milhão, duzentos e cinquenta mil reais",
    # mas "dois milhões, quatrocentos e oitenta mil e quinhentos reais".
    *inicio, (ultimo_texto, ultimo_valor) = grupos
    liga_com_e = ultimo_valor < 100 or ultimo_valor % 100 == 0
    return ", ".join(t for t, _ in inicio) + (" e " if liga_com_e else ", ") + ultimo_texto


def analisar(valor: str) -> tuple[int, int]:
    """Extrai (reais, centavos) de um texto tipo "R$ 385.000,00".

    Recusa valor escrito por extenso ou abreviado. Sem isso, "700 mil" seria
    lido como 700 — o documento sairia com R$ 700,00 no lugar de R$ 700.000,00,
    e nada no resultado denunciaria o erro. Melhor pedir o número.
    """
    texto = str(valor).strip()
    sobra = re.sub(r"(R\$|\s)", "", texto, flags=re.IGNORECASE)
    if re.search(r"[^\d.,-]", sobra):
        raise ValorInvalido(
            f"Valor precisa vir em algarismos: {valor!r}. "
            'Use "R$ 700.000,00" ou "700000" — nunca "700 mil" ou "setecentos mil".'
        )

    limpo = sobra.replace(".", "").replace(",", ".")
    try:
        numero = float(limpo)
    except ValueError as exc:
        raise ValorInvalido(f"Valor não reconhecido: {valor!r}") from exc
    if numero <= 0:
        raise ValorInvalido(f"Valor precisa ser maior que zero: {valor!r}")
    reais = int(numero + 1e-9)
    return reais, round((numero - reais) * 100)


def por_extenso(valor: str) -> str:
    """ "R$ 385.000,00" -> "trezentos e oitenta e cinco mil reais" """
    reais, centavos = analisar(valor)
    # milhão/bilhão exatos pedem "de reais": "um milhão de reais"
    exato_em_milhoes = reais >= 1_000_000 and reais % 1_000_000 == 0
    moeda = "de reais" if exato_em_milhoes else ("real" if reais == 1 else "reais")
    partes = [f"{inteiro_por_extenso(reais)} {moeda}"]
    if centavos:
        partes.append(f"{inteiro_por_extenso(centavos)} {'centavo' if centavos == 1 else 'centavos'}")
    return " e ".join(partes)


def formatar(valor: str) -> str:
    """Normaliza para o formato do documento: "R$ 385.000,00"."""
    reais, centavos = analisar(valor)
    return f"R$ {reais:,.0f}".replace(",", ".") + f",{centavos:02d}"
