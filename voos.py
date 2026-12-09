"""
Monitor de passagens aéreas (Google Flights)
============================================
Lê as buscas em `voos.json` e procura passagens de ida e volta no Google
Flights (via biblioteca `fast-flights`, de graça e sem chave de API).

Cada busca gera várias combinações de datas (ida a cada 3 dias, ficando de
`dias_min` a `dias_max` dias). Como são muitas, cada execução só confere as
que estão há mais tempo sem conferir, e a lista toda é varrida em poucos dias.

Avisa no WhatsApp quando uma combinação fica abaixo do `preco_alvo`, ou quando
cai mais ainda depois de já ter avisado. O estado fica em `estado_voos.json`.
"""

import json
import random
import time
from datetime import date, timedelta
from pathlib import Path

from fast_flights import FlightQuery, Passengers, create_query, fetch_flights_html
from selectolax.lexbor import LexborHTMLParser

BASE_DIR = Path(__file__).parent
VOOS_FILE = BASE_DIR / "voos.json"
ESTADO_VOOS_FILE = BASE_DIR / "estado_voos.json"

PASSO_DIAS_IDA = 3
CONSULTAS_POR_EXECUCAO = 30
FALHAS_PARA_AVISAR = 3
MAX_OFERTAS_NA_MENSAGEM = 5


def brl(valor):
    return f"R$ {valor:,.0f}".replace(",", ".")


def data_br(iso):
    return date.fromisoformat(iso).strftime("%d/%m/%Y")


def duracoes(busca):
    dmin, dmax = busca.get("dias_min", 7), busca.get("dias_max", 14)
    return sorted({dmin, (dmin + dmax) // 2, dmax})


def combinacoes(busca, hoje):
    """Todas as (ida, volta) que essa busca cobre, a partir de hoje."""
    inicio = hoje + timedelta(days=busca.get("a_partir_de_dias", 14))
    fim = hoje + timedelta(days=busca.get("ate_dias", 240))
    ida = inicio
    while ida <= fim:
        for d in duracoes(busca):
            yield ida.isoformat(), (ida + timedelta(days=d)).isoformat()
        ida += timedelta(days=PASSO_DIAS_IDA)


def montar_query(busca, ida, volta):
    return create_query(
        flights=[
            FlightQuery(date=ida, from_airport=busca["origem"], to_airport=busca["destino"]),
            FlightQuery(date=volta, from_airport=busca["destino"], to_airport=busca["origem"]),
        ],
        trip="round-trip",
        seat="economy",
        passengers=Passengers(adults=busca.get("adultos", 1)),
        language="pt-BR",
        currency="BRL",
        hide_separate_and_self_transfer=True,
    )


class PaginaInesperada(Exception):
    """O Google devolveu algo que não é a página de resultados (bloqueio, captcha...)."""


def extrair_voos(html):
    """Lê os voos do JSON embutido na página do Google Flights.

    O parser do fast-flights só olha a seção "Outros voos" (payload[3]) e
    ignora "Melhores voos" (payload[2]). Em rotas com poucas opções, tudo cai
    em "Melhores" e ele devolve vazio, então aqui lemos as duas.
    """
    script = LexborHTMLParser(html).css_first(r"script.ds\:1")
    if script is None:
        raise PaginaInesperada(f"sem dados de voos na página ({len(html)} bytes)")
    texto = script.text()
    if "data:" not in texto:
        raise PaginaInesperada("bloco de dados vazio")
    bruto = texto.split("data:", 1)[1].rsplit(",", 1)[0]
    if bruto.endswith("errorHasStatus: true"):
        return []
    payload = json.loads(bruto)

    voos = []
    for secao in (2, 3):
        try:
            itens = payload[secao][0] or []
        except (IndexError, TypeError):
            continue
        for item in itens:
            try:
                voo, preco = item[0], item[1][0][1]
                if preco:
                    voos.append((preco, voo[1] or [], len(voo[2]) - 1))
            except (IndexError, TypeError):
                continue
    return voos


def consultar(busca, ida, volta):
    """Retorna (preco, descricao, link) da opção mais barata, ou None se não há voos."""
    query = montar_query(busca, ida, volta)
    voos = extrair_voos(fetch_flights_html(query))
    if not voos:
        # Às vezes o Google responde vazio quando recebe muitas consultas seguidas
        time.sleep(8)
        voos = extrair_voos(fetch_flights_html(query))
    if not voos:
        return None
    preco, companhias, paradas = min(voos, key=lambda v: v[0])
    escalas = "direto" if paradas == 0 else f"{paradas} escala{'s' if paradas > 1 else ''}"
    descricao = f"{', '.join(companhias)} · {escalas}"
    return preco, descricao, query.url()


def checar_busca(busca, estado_busca, hoje):
    """Confere um lote de datas da busca. Retorna (ofertas_novas, aviso_de_falha)."""
    alvo = busca["preco_alvo"]
    datas = estado_busca.setdefault("datas", {})

    todas = list(combinacoes(busca, hoje))
    chaves_validas = {f"{i}|{v}" for i, v in todas}
    for chave in list(datas):
        if chave not in chaves_validas:
            del datas[chave]

    # Primeiro as que nunca foram conferidas, depois as mais antigas
    random.shuffle(todas)
    todas.sort(key=lambda iv: datas.get(f"{iv[0]}|{iv[1]}", {}).get("checado_em", ""))
    lote = todas[:CONSULTAS_POR_EXECUCAO]

    ofertas, sucessos = [], 0
    for ida, volta in lote:
        chave = f"{ida}|{volta}"
        info = datas.setdefault(chave, {})
        try:
            resultado = consultar(busca, ida, volta)
        except Exception as e:
            print(f"  ❌ {ida} → {volta}: {type(e).__name__}: {e}")
            time.sleep(5)
            continue

        sucessos += 1
        info["checado_em"] = time.strftime("%Y-%m-%d %H:%M", time.gmtime())
        if resultado is None:
            print(f"  {ida} → {volta}: sem voos")
            info.pop("preco", None)
            continue

        preco, descricao, link = resultado
        info["preco"] = preco
        info["descricao"] = descricao
        print(f"  {ida} → {volta}: {brl(preco)} ({descricao})")

        if preco < alvo:
            if info.get("preco_avisado") is None or preco < info["preco_avisado"]:
                info["preco_avisado"] = preco
                ofertas.append((preco, ida, volta, descricao, link))
        else:
            info.pop("preco_avisado", None)

        time.sleep(random.uniform(2, 4))

    aviso_falha = None
    if lote and sucessos == 0:
        estado_busca["falhas_seguidas"] = estado_busca.get("falhas_seguidas", 0) + 1
        if estado_busca["falhas_seguidas"] == FALHAS_PARA_AVISAR:
            aviso_falha = (
                f"⚠️ A busca de passagens \"{busca['nome']}\" falhou nas últimas "
                f"{FALHAS_PARA_AVISAR} execuções. Talvez o Google tenha bloqueado ou mudado o site."
            )
    else:
        estado_busca["falhas_seguidas"] = 0

    com_preco = [(d["preco"], k) for k, d in datas.items() if "preco" in d]
    if com_preco:
        preco, chave = min(com_preco)
        ida, volta = chave.split("|")
        print(f"  Menor preço conhecido: {brl(preco)} ({data_br(ida)} → {data_br(volta)})")
    print(f"  {len([d for d in datas.values() if 'checado_em' in d])}/{len(todas)} datas já conferidas")

    return ofertas, aviso_falha


def checar_voos():
    """Retorna a lista de mensagens a mandar no WhatsApp."""
    config = json.loads(VOOS_FILE.read_text(encoding="utf-8")) if VOOS_FILE.exists() else {}
    buscas = config.get("buscas", [])
    if not buscas:
        return []

    estado = (
        json.loads(ESTADO_VOOS_FILE.read_text(encoding="utf-8"))
        if ESTADO_VOOS_FILE.exists() else {}
    )
    hoje = date.today()
    mensagens = []

    for busca in buscas:
        chave_busca = f"{busca['origem']}-{busca['destino']}"
        print(f"✈️  {busca['nome']} (alvo {brl(busca['preco_alvo'])})")
        ofertas, aviso_falha = checar_busca(busca, estado.setdefault(chave_busca, {}), hoje)

        if ofertas:
            ofertas.sort()
            linhas = [
                f"💰 *{brl(p)}* · {data_br(i)} → {data_br(v)}\n   {d}\n   🔗 {link}"
                for p, i, v, d, link in ofertas[:MAX_OFERTAS_NA_MENSAGEM]
            ]
            extra = len(ofertas) - MAX_OFERTAS_NA_MENSAGEM
            if extra > 0:
                linhas.append(f"(+{extra} outras datas abaixo do alvo)")
            mensagens.append(
                f"✈️ *PASSAGEM BARATA: {busca['nome']}*\n"
                f"Ida e volta, alvo {brl(busca['preco_alvo'])}\n\n" + "\n\n".join(linhas)
            )
        if aviso_falha:
            mensagens.append(aviso_falha)

    buscas_atuais = {f"{b['origem']}-{b['destino']}" for b in buscas}
    for chave in list(estado):
        if chave not in buscas_atuais:
            del estado[chave]

    ESTADO_VOOS_FILE.write_text(
        json.dumps(estado, indent=2, ensure_ascii=False, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return mensagens
