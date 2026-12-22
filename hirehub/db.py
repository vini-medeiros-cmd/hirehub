"""Banco SQLite: esquema, gravação da coleta e as consultas que o site faz.

A filtragem acontece em SQL, nunca no navegador. A base passa de dezenas de
milhares de linhas e o site precisa abrir rápido numa VPS pequena — o SQLite
resolve em milissegundos e a página recebe uma dúzia de resultados por vez.
"""
import sqlite3
from datetime import datetime, timedelta, timezone

from . import config, texto

POR_PAGINA = 20
# Vaga é "NOVA" quando foi publicada nas últimas 24 horas.
JANELA_NOVA_HORAS = 24

ESQUEMA = """
CREATE TABLE IF NOT EXISTS vagas (
  id            TEXT PRIMARY KEY,
  link          TEXT NOT NULL UNIQUE,
  titulo        TEXT NOT NULL,
  empresa       TEXT,
  fonte         TEXT NOT NULL,
  local         TEXT,
  modalidade    TEXT,
  -- Hoje só a Sólides publica salário; nas outras fica vazio.
  salario       TEXT,
  -- Texto puro, não HTML. Ver texto.texto_de_html().
  descricao     TEXT,
  publicada_em  TEXT,
  -- Quando a vaga ENTROU no HireHub. Nunca é sobrescrito.
  vista_em      TEXT NOT NULL,
  -- Carimbo da coleta que viu esta vaga por último. "No ar" é derivado disto.
  coleta        TEXT NOT NULL,
  -- Colunas desnormalizadas para busca sem acento (ver texto.chave_busca).
  busca_titulo  TEXT,
  busca_local   TEXT,
  -- "No ar" MATERIALIZADO, recalculado ao fim de cada coleta. Ver FORA_DO_AR e
  -- atualizar_no_ar(). Vaga nova nasce no ar: acabou de ser vista.
  no_ar         INTEGER NOT NULL DEFAULT 1
);

-- Uma linha por conector. É a origem da página /status.
CREATE TABLE IF NOT EXISTS fontes (
  id            TEXT PRIMARY KEY,
  nome          TEXT NOT NULL,
  ultima_coleta TEXT,
  ultimo_ok     TEXT,
  vagas         INTEGER DEFAULT 0,
  novas         INTEGER DEFAULT 0,
  duracao       REAL,
  erro          TEXT,
  -- A fonte entrega tudo ou só uma janela? Decide se ela pode marcar vagas
  -- como "saiu do ar". Ver fontes.Fonte.cobertura_completa e FORA_DO_AR.
  cobertura_completa INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS meta (chave TEXT PRIMARY KEY, valor TEXT);
"""


# Índices aplicados DEPOIS das migrações, não dentro do ESQUEMA: um índice
# pode referenciar coluna que só existe após o ALTER, e num banco já em uso
# isso falha com "no such column" antes de a migração rodar.
INDICES = """
CREATE INDEX IF NOT EXISTS idx_publicada ON vagas(publicada_em DESC);
-- O índice da listagem. As TRÊS colunas na ordem exata do ORDER BY: sem o `id`
-- no fim, o desempate obriga um "USE TEMP B-TREE FOR RIGHT PART OF ORDER BY",
-- e aí o SQLite materializa as linhas filtradas antes de cortar as 20 da
-- página. Numa base que não cabe no cache, isso é leitura de disco à toa.
-- Medido com cache de 2 MB, página 100: 12,2ms com o índice sem `id`, 0,4ms
-- com ele.
CREATE INDEX IF NOT EXISTS idx_listagem ON vagas(no_ar, publicada_em DESC, id);
-- Cobre o filtro de "publicadas nas últimas 24h" da home, que não ordena.
CREATE INDEX IF NOT EXISTS idx_no_ar_publicada ON vagas(no_ar, publicada_em DESC);
-- Os filtros da barra lateral. Sem eles, `modalidade = ?` e `fonte = ?` só
-- podem ser conferidos linha a linha: o índice da listagem entrega as 320 mil
-- linhas no ar e cada uma precisa ser buscada na tabela para ler a coluna.
-- Num banco de 1,4 GB que não cabe na RAM, isso é ida ao disco 320 mil vezes,
-- e o COUNT da paginação paga esse preço inteiro antes de desenhar a página —
-- foi o que manteve o 504 em /vagas?modalidade=remote depois de o WAL já estar
-- resolvido. As quatro colunas na ordem exata servem o WHERE, o ORDER BY e o
-- desempate por id de uma vez, sem B-tree temporário.
-- As colunas de busca VÃO NO FIM, e não é enfeite: ali elas não atrapalham o
-- ORDER BY (que depende das três primeiras) e ainda assim deixam o `LIKE` ser
-- testado dentro do índice. Sem isso, combinar busca com filtro era o pior
-- caso de todos: `fonte=gupy` é a maioria da base, então entrar por essa
-- coluna significa percorrer quase tudo buscando cada linha na tabela de
-- 1,5 GB só para ler o título. Medido com 120 mil linhas e termo raro:
-- 322,8ms sem as colunas, 26,3ms com elas.
-- Nome novo porque CREATE INDEX IF NOT EXISTS não altera índice existente; os
-- DROP abaixo tiram os antigos e são inócuos depois da primeira vez.
DROP INDEX IF EXISTS idx_modalidade;
DROP INDEX IF EXISTS idx_fonte_listagem;
CREATE INDEX IF NOT EXISTS idx_modalidade_q ON vagas(no_ar, modalidade, publicada_em DESC, id, busca_titulo, busca_local);
CREATE INDEX IF NOT EXISTS idx_fonte_q ON vagas(no_ar, fonte, publicada_em DESC, id, busca_titulo, busca_local);
-- A busca por texto. `LIKE '%termo%'` tem curinga à esquerda, então NENHUM
-- índice consegue saltar direto para as linhas — isso é definição, não
-- descuido. O que o índice resolve é outra coisa: sem ele, conferir
-- `busca_titulo` obriga a buscar cada linha na TABELA, e a tabela pesa 1,4 GB
-- porque carrega a coluna `descricao`. Com as colunas todas no índice, a
-- varredura acontece dentro dele — uns 30 MB de títulos, que cabem na RAM.
-- Medido em 120 mil linhas com cache de 2 MB: 360ms contra 23ms, e o plano
-- passa de SEARCH para COVERING INDEX. Na VPS a diferença é maior ainda,
-- porque lá a tabela não cabe no cache de jeito nenhum.
-- A ordenação ainda custa um B-tree temporário: o índice não pode servir ao
-- ORDER BY quando a coluna anterior é filtrada por LIKE em vez de igualdade.
-- Resolver isso de verdade é FTS5, que já vem no SQLite; este índice é o que
-- cabia numa linha.
CREATE INDEX IF NOT EXISTS idx_busca ON vagas(no_ar, busca_titulo, publicada_em DESC, id);
CREATE INDEX IF NOT EXISTS idx_busca_local ON vagas(no_ar, busca_local, publicada_em DESC, id);
CREATE INDEX IF NOT EXISTS idx_fonte ON vagas(fonte);
CREATE INDEX IF NOT EXISTS idx_coleta ON vagas(coleta);
CREATE INDEX IF NOT EXISTS idx_sem_descricao ON vagas(fonte) WHERE descricao IS NULL;
"""


# Colunas acrescentadas depois que já havia banco em produção. CREATE TABLE IF
# NOT EXISTS não altera tabela existente, então elas entram por ALTER.
MIGRACOES = [
    ("fontes", "cobertura_completa", "INTEGER DEFAULT 0"),
    # Até quando a origem pediu para não ser incomodada (429). Persistido
    # porque cada coleta é um processo novo: em memória, a espera se perderia
    # e a rodada seguinte voltaria a bater na porta de quem já disse não.
    ("fontes", "bloqueado_ate", "TEXT"),
    # Materializa o "no ar". Era calculado por consulta, com uma subconsulta
    # correlacionada por linha: a 20 mil vagas custava 60ms, a 155 mil passava
    # de 2 segundos com cache frio — e forçava varredura completa, impedindo
    # qualquer índice. Agora é uma coluna, atualizada uma vez por coleta.
    ("vagas", "no_ar", "INTEGER NOT NULL DEFAULT 1"),
]


def _migrar(con):
    for tabela, coluna, tipo in MIGRACOES:
        existentes = {c["name"] for c in con.execute(f"PRAGMA table_info({tabela})")}
        if coluna not in existentes:
            con.execute(f"ALTER TABLE {tabela} ADD COLUMN {coluna} {tipo}")
    con.commit()


# Teto do arquivo do WAL. Acima disto um checkpoint devolve o excedente ao
# sistema em vez de deixar o arquivo esticado para sempre.
LIMITE_WAL = 64 * 1024 * 1024


def drenar_wal(con, espera_s=120):
    """Devolve o WAL ao banco e trunca o arquivo. Chamada ao fim da coleta.

    Em WAL, o VACUUM reescreve o banco INTEIRO através do WAL: um banco de
    1,4 GB produz um WAL de 1,4 GB. O autocheckpoint não resolve — ele é
    passivo e desiste enquanto houver leitor, e o site lê o tempo todo. Com
    `journal_size_limit` no padrão -1, o arquivo ainda por cima nunca encolhe.
    Resultado: o WAL de cada coleta ficava, e em 22/12/2026 chegou a 1,4 GB,
    maior que o próprio banco.

    O preço apareceu no lugar menos provável: ler a tabela `meta`, que tem uma
    dúzia de linhas, passou a custar 21 segundos — achar a página atual dela
    significa percorrer o índice de um WAL com 345 mil frames. Como TODA página
    do site chama `contagens()`, e `contagens()` começa por `ler_meta()`, o
    site inteiro parou atrás disso e o nginx passou a devolver 504. As
    consultas de vaga continuavam em 1ms o tempo todo, o que despistou.

    TRUNCATE precisa que nenhum leitor esteja no meio de uma leitura, por isso
    o `busy_timeout`: a coleta espera o site terminar o que está servindo em
    vez de desistir na hora.

    Devolve (frames, devolvidos), ou (-1, -1) se não deu para drenar.
    """
    con.execute(f"PRAGMA busy_timeout = {espera_s * 1000}")
    ocupado, frames, devolvidos = con.execute(
        "PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    return (-1, -1) if ocupado else (frames, devolvidos)


def abrir(somente_leitura=False):
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    if somente_leitura and config.BANCO.exists():
        con = sqlite3.connect(f"file:{config.BANCO}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        return con
    con = sqlite3.connect(config.BANCO)
    # WAL deixa o site ler enquanto a coleta escreve, sem travar a página.
    con.execute("PRAGMA journal_mode=WAL")
    # Sem este teto o arquivo do WAL só cresce: o padrão é -1, que nunca
    # devolve espaço ao disco nem depois de um checkpoint. Ver drenar_wal().
    con.execute(f"PRAGMA journal_size_limit = {LIMITE_WAL}")
    con.executescript(ESQUEMA)
    con.row_factory = sqlite3.Row
    _migrar(con)
    con.executescript(INDICES)
    return con


# ------------------------------------------------------------------ gravação

def salvar(con, vagas, carimbo):
    """Grava as vagas de uma coleta e devolve quantas eram inéditas.

    O próprio banco é a memória do que já foi visto: vaga inédita é a que ainda
    não tem linha. Não existe arquivo de estado separado para dessincronizar.

    Dois campos são preservados no conflito, de propósito:

      * `vista_em` — é a data de entrada no HireHub. Sobrescrever faria o site
        inteiro parecer novo a cada 6 horas.
      * `descricao` — custa uma requisição extra por vaga em algumas fontes.
        A listagem seguinte vem sem descrição, e o COALESCE evita que ela
        apague o que o enriquecimento já tinha buscado.

    Os demais campos são atualizados: o anúncio pode ter sido editado na origem.
    """
    if not vagas:
        return 0
    antes = con.execute("SELECT COUNT(*) FROM vagas").fetchone()[0]
    con.executemany(
        """
        INSERT INTO vagas (id, link, titulo, empresa, fonte, local, modalidade,
                           salario, descricao, publicada_em, vista_em, coleta,
                           busca_titulo, busca_local)
        VALUES (:id, :link, :titulo, :empresa, :fonte, :local, :modalidade,
                :salario, :descricao, :publicada_em, :carimbo, :carimbo,
                :busca_titulo, :busca_local)
        ON CONFLICT(id) DO UPDATE SET
          titulo=excluded.titulo,
          empresa=excluded.empresa,
          local=excluded.local,
          modalidade=excluded.modalidade,
          salario=COALESCE(NULLIF(excluded.salario, ''), vagas.salario),
          descricao=COALESCE(excluded.descricao, vagas.descricao),
          publicada_em=COALESCE(excluded.publicada_em, vagas.publicada_em),
          busca_titulo=excluded.busca_titulo,
          busca_local=excluded.busca_local,
          coleta=excluded.coleta
        """,
        [_para_linha(v, carimbo) for v in vagas],
    )
    con.commit()
    return con.execute("SELECT COUNT(*) FROM vagas").fetchone()[0] - antes


def _para_linha(vaga, carimbo):
    link = vaga["link"]
    return {
        "id": texto.id_da_vaga(link),
        "link": link,
        "titulo": (vaga.get("titulo") or "").strip(),
        "empresa": (vaga.get("empresa") or "").strip(),
        "fonte": vaga["fonte"],
        "local": vaga.get("local") or "",
        "modalidade": vaga.get("modalidade") or "",
        "salario": vaga.get("salario") or "",
        "descricao": vaga.get("descricao") or None,
        "publicada_em": vaga.get("publicada_em"),
        "carimbo": carimbo,
        "busca_titulo": texto.chave_busca(vaga.get("titulo"), vaga.get("empresa")),
        "busca_local": texto.chave_busca(vaga.get("local")),
    }


CAMPOS_DETALHE = ("descricao", "publicada_em", "salario", "local", "modalidade")


def gravar_detalhes(con, detalhes):
    """detalhes: [(id_da_vaga, {campo: valor})], vindo do enriquecimento.

    `descricao` recebe string vazia quando a busca falhou, nunca NULL: é assim
    que uma vaga sem descrição obtenível para de ser tentada em toda execução.
    Sem isso, um punhado de anúncios quebrados consumiria a cota de detalhes
    para sempre e o enriquecimento nunca alcançaria o resto da base.
    """
    if not detalhes:
        return 0
    linhas = []
    for id_vaga, campos in detalhes:
        campos = {k: v for k, v in (campos or {}).items() if k in CAMPOS_DETALHE}
        campos.setdefault("descricao", "")
        linhas.append((campos, id_vaga))
    # Um UPDATE por conjunto de campos distinto; na prática são 1 ou 2 formatos.
    for campos, id_vaga in linhas:
        atribuicoes = ", ".join(f"{c}=COALESCE(?, {c})" for c in campos)
        con.execute(f"UPDATE vagas SET {atribuicoes} WHERE id=?",
                    (*campos.values(), id_vaga))
    con.commit()
    return len(linhas)


def pendentes_detalhe(con, fonte, limite):
    """Vagas da fonte que ainda nunca passaram pelo enriquecimento."""
    linhas = con.execute(
        "SELECT id, link FROM vagas WHERE fonte=? AND descricao IS NULL "
        "ORDER BY publicada_em DESC LIMIT ?",
        (fonte, limite),
    ).fetchall()
    return [dict(l) for l in linhas]


def podar(con, dias):
    """Remove vagas que a origem não mostra há `dias`.

    Vaga fora do ar continua listada por um tempo de propósito: se ela sumisse
    da base no instante em que sai da API, um anúncio publicado e despublicado
    entre duas coletas nunca teria existido para quem usa o site.

    O corte é por `coleta` — a última vez que a vaga foi VISTA —, não por
    `vista_em`, que é quando ela ENTROU e nunca muda. Usar `vista_em` apagava
    por idade em vez de por ausência: uma vaga aberta havia mais de `dias`,
    coletada na mesma manhã, era removida junto com as mortas. O docstring
    antigo já dizia "vagas que sumiram da origem"; a condição é que não dizia.
    """
    corte = (datetime.now(timezone.utc) - timedelta(days=dias)).isoformat()
    cur = con.execute("DELETE FROM vagas WHERE coleta < ?", (corte,))
    con.commit()
    return cur.rowcount


def anotar_fonte(con, id_fonte, nome, **campos):
    colunas = ", ".join(f"{c}=excluded.{c}" for c in campos)
    con.execute(
        f"""INSERT INTO fontes (id, nome, {', '.join(campos)})
            VALUES (?, ?, {', '.join('?' * len(campos))})
            ON CONFLICT(id) DO UPDATE SET nome=excluded.nome, {colunas}""",
        (id_fonte, nome, *campos.values()),
    )
    con.commit()


def gravar_meta(con, **valores):
    con.executemany(
        "INSERT INTO meta (chave, valor) VALUES (?, ?) "
        "ON CONFLICT(chave) DO UPDATE SET valor=excluded.valor",
        [(k, str(v)) for k, v in valores.items()],
    )
    con.commit()


# ------------------------------------------------------------------ consultas

def ler_meta(con):
    try:
        return dict(con.execute("SELECT chave, valor FROM meta").fetchall())
    except sqlite3.OperationalError:
        return {}


def horas_bloqueada(con, id_fonte):
    """Horas que ainda faltam da espera pedida pela origem num 429. 0 = liberada."""
    try:
        linha = con.execute(
            "SELECT bloqueado_ate FROM fontes WHERE id=?", (id_fonte,)).fetchone()
    except sqlite3.OperationalError:
        return 0.0
    if not linha or not linha["bloqueado_ate"]:
        return 0.0
    try:
        ate = datetime.fromisoformat(linha["bloqueado_ate"])
    except ValueError:
        return 0.0
    return max(0.0, (ate - datetime.now(timezone.utc)).total_seconds() / 3600)


def status_fontes(con):
    try:
        linhas = con.execute(
            "SELECT * FROM fontes ORDER BY nome COLLATE NOCASE").fetchall()
    except sqlite3.OperationalError:
        return []
    return [dict(l) for l in linhas]


# "No ar" = a vaga foi vista na última coleta BEM-SUCEDIDA DA PRÓPRIA FONTE,
# e só vale para fontes de cobertura exaustiva.
#
# Duas condições, cada uma corrigindo um jeito de esconder vaga aberta:
#
#   * `fontes.ultimo_ok`, e não a última coleta global. Se a InHire falhasse
#     numa rodada, as 8.900 vagas dela ficariam com `coleta` mais antigo que o
#     carimbo global e sumiriam em bloco — 45% do catálogo apagado por um blip
#     de rede. A fonte que falha não move o próprio marco.
#
#   * `cobertura_completa = 1`. Numa fonte com janela, a vaga some da coleta
#     porque chegaram outras mais novas, não porque fechou. Medido: uma coleta
#     só da Gupy tirou do ar 1.740 vagas publicadas nos últimos 3 dias, todas
#     abertas. Fontes com janela nunca marcam nada como fora do ar.
#
# Isto era um predicado avaliado EM TODA CONSULTA, com uma subconsulta
# correlacionada por linha. A 20 mil vagas custava 60ms; a 155 mil passava de
# 2 segundos com cache frio, e impedia qualquer índice porque forçava varredura
# completa. Agora é uma coluna, recalculada uma vez por coleta — que é
# exatamente quando o valor pode mudar.
def atualizar_no_ar(con):
    """Recalcula a coluna `no_ar`. Chamada ao fim da coleta, nunca na consulta.

    Devolve quantas vagas estão fora do ar.

    Dois UPDATEs simples em vez de um com subconsulta: a versão com `EXISTS`
    correlacionado avaliava a subconsulta por linha e levava 22 segundos em 96
    mil vagas. Estes dois usam índice e levam milissegundos — e só tocam nas
    linhas que realmente mudam, o que também encurta o WAL.
    """
    marcos = con.execute(
        "SELECT id, ultimo_ok FROM fontes "
        "WHERE cobertura_completa = 1 AND ultimo_ok IS NOT NULL").fetchall()

    # Tudo volta para "no ar"; em seguida, cada fonte exaustiva derruba o que
    # não viu na última coleta bem-sucedida DELA. Fonte com janela nunca entra
    # aqui — ausência ali não significa vaga encerrada.
    con.execute("UPDATE vagas SET no_ar = 1 WHERE no_ar = 0")
    for fonte, marco in marcos:
        con.execute(
            "UPDATE vagas SET no_ar = 0 WHERE fonte = ? AND coleta < ? AND no_ar = 1",
            (fonte, marco))
    con.commit()
    return con.execute("SELECT COUNT(*) FROM vagas WHERE no_ar = 0").fetchone()[0]


def _filtros(criterios):
    onde, valores = ["1=1"], []

    # Ligado por padrão: quem chega ao site quer vaga aberta. Quem quiser o
    # histórico marca a opção, e aí o card avisa quais saíram do ar.
    if not criterios.get("incluir_fora_do_ar"):
        onde.append("vagas.no_ar = 1")

    termo = texto.chave_busca(criterios.get("q"))
    if termo:
        # Todas as palavras precisam aparecer, em qualquer ordem: quem busca
        # "analista python" não quer só o título que traz essa expressão exata.
        for palavra in termo.split():
            onde.append("busca_titulo LIKE ?")
            valores.append(f"%{palavra}%")

    onde_local = texto.chave_busca(criterios.get("local"))
    if onde_local:
        onde.append("busca_local LIKE ?")
        valores.append(f"%{onde_local}%")

    modalidade = criterios.get("modalidade")
    if modalidade in config.MODALIDADES:
        onde.append("modalidade = ?")
        valores.append(modalidade)

    fonte = criterios.get("fonte")
    if fonte:
        onde.append("fonte = ?")
        valores.append(fonte)

    dias = criterios.get("dias") or 0
    if dias > 0:
        corte = (datetime.now(timezone.utc) - timedelta(days=dias)).isoformat()
        onde.append("publicada_em >= ?")
        valores.append(corte)

    return " AND ".join(onde), valores


def _sem_filtro_do_usuario(criterios):
    return not any(criterios.get(c) for c in
                   ("q", "local", "modalidade", "fonte", "dias",
                    "incluir_fora_do_ar"))


COLUNAS_LISTAGEM = ("id, link, titulo, empresa, fonte, local, modalidade, "
                    "salario, publicada_em, vista_em, no_ar")


def _indice_de_texto(criterios):
    """Qual índice forçar quando o filtro é LIKE. Vazio = deixa o SQLite decidir.

    Sem isto o planejador escolhe `idx_listagem`, porque ele serve ao ORDER BY
    e evita ordenar. A troca é péssima: para testar o título, cada linha
    precisa ser buscada na tabela de 1,5 GB. Com termo comum ele acha 20 cedo
    e ninguém nota; com termo raro percorre as 320 mil linhas. Medido na VPS:
    `q=analista` 320ms, `q=zzzinexistente` 36.995ms.

    Forçar `idx_busca` inverte a troca — ordena, mas varre só o índice. O
    tempo deixa de depender da sorte de o termo ser popular.

    Só vale com `no_ar = 1` no filtro: é a primeira coluna do índice, e sem
    ela o SQLite não tem por onde começar.
    """
    if criterios.get("incluir_fora_do_ar"):
        return ""
    # Havendo filtro de igualdade, ele é o melhor ponto de partida e a dica
    # atrapalha: `idx_busca` não carrega `modalidade` nem `fonte`, então cada
    # título que casa teria de ser buscado na tabela só para conferir a outra
    # coluna — 33 mil idas, no caso de "analista". Deixado em paz, o SQLite
    # entra por `idx_modalidade`, que começa pelas ~8 mil remotas e já vem na
    # ordem do ORDER BY. Forçar aqui levou /vagas?q=analista&modalidade=remote
    # de volta aos 90s depois de a busca sozinha já estar em 1,5s.
    if criterios.get("modalidade") in config.MODALIDADES or criterios.get("fonte"):
        return ""
    if texto.chave_busca(criterios.get("q")):
        return " INDEXED BY idx_busca"
    if texto.chave_busca(criterios.get("local")):
        return " INDEXED BY idx_busca_local"
    return ""


def buscar(con, criterios, pagina=0, por_pagina=POR_PAGINA):
    filtro, valores = _filtros(criterios)
    dica = _indice_de_texto(criterios)

    # Sem nenhum filtro, o total É o que a coleta já contou — não há por que
    # recontar. É o caso da /vagas aberta direto, a página mais visitada, e
    # recontar ali significava percorrer 200 mil linhas que não cabem no cache.
    if _sem_filtro_do_usuario(criterios):
        total = contagens(con)["total"]
    else:
        total = con.execute(
            f"SELECT COUNT(*) FROM vagas{dica} WHERE {filtro}",
            valores).fetchone()[0]
    if dica:
        # Join adiado: a varredura e a ordenação acontecem dentro do índice,
        # que só tem títulos; a tabela gorda é tocada para as 20 linhas da
        # página e mais nada. Fazer o SELECT inteiro com INDEXED BY buscaria
        # na tabela toda linha que casa — 33 mil, no caso de "analista".
        return total, [dict(l) for l in con.execute(
            f"""SELECT v.{COLUNAS_LISTAGEM.replace(", ", ", v.")}
                FROM (SELECT id, publicada_em FROM vagas{dica}
                      WHERE {filtro}
                      ORDER BY publicada_em DESC, id
                      LIMIT ? OFFSET ?) p
                JOIN vagas v ON v.id = p.id
                ORDER BY p.publicada_em DESC, p.id""",
            valores + [por_pagina, pagina * por_pagina]).fetchall()]
    linhas = con.execute(
        f"""SELECT {COLUNAS_LISTAGEM}
            FROM vagas WHERE {filtro}
            -- Sem data vai para o fim: não dá para ordenar pelo critério que
            -- o usuário escolheu se justamente esse dado não existe. No SQLite
            -- o DESC já põe NULL por último, então NÃO existe aqui um
            -- `publicada_em IS NULL` — ele seria redundante, e pior: por ser
            -- expressão, impedia o índice de servir à ordenação e obrigava um
            -- B-tree temporário com as 95 mil linhas filtradas a cada página.
            ORDER BY publicada_em DESC, id
            LIMIT ? OFFSET ?""",
        valores + [por_pagina, pagina * por_pagina],
    ).fetchall()
    return total, [dict(l) for l in linhas]


def por_id(con, id_vaga):
    """Busca por id ignora o filtro de "no ar" de propósito.

    Quem chegou aqui tem o link na mão — veio de um compartilhamento, de um
    buscador ou do próprio histórico. Devolver 404 porque o anúncio saiu do ar
    esconde a informação de quem foi atrás dela; a página abre e avisa.
    """
    linha = con.execute(
        "SELECT * FROM vagas WHERE id = ?", (id_vaga,)).fetchone()
    return dict(linha) if linha else None


def relacionadas(con, vaga, limite=4):
    """Outras vagas com título parecido, para a página de detalhes não ser um beco.

    Aqui o filtro de "no ar" vale: sugerir uma vaga fechada a quem está olhando
    outra não ajuda ninguém.
    """
    primeira = (vaga.get("busca_titulo") or "").split()
    if not primeira:
        return []
    return [dict(l) for l in con.execute(
        f"""SELECT id, link, titulo, empresa, local, fonte, modalidade, salario,
                   publicada_em, 1 AS no_ar
            FROM vagas WHERE busca_titulo LIKE ? AND id != ? AND no_ar = 1
            ORDER BY publicada_em DESC LIMIT ?""",
        (f"%{primeira[0]}%", vaga["id"], limite),
    ).fetchall()]


VAZIO = {"total": 0, "novas": 0, "empresas": 0, "fora_do_ar": 0}


def contagens_completas(con):
    """Recalcula tudo varrendo a tabela. Chamada SÓ ao fim da coleta.

    `COUNT(DISTINCT empresa)` precisa ler a coluna `empresa` de TODAS as
    linhas. Medido com cache quente: 250ms. Na VPS, com 688 MB de banco e 945
    MB de RAM, a tabela não cabe no cache: a varredura vira leitura de disco e
    chegou a 32 segundos com uma coleta disputando o mesmo disco — o bastante
    para o nginx desistir e devolver 504.
    """
    corte = (datetime.now(timezone.utc)
             - timedelta(hours=JANELA_NOVA_HORAS)).isoformat()
    try:
        total, novas, empresas, fora = con.execute(
            """SELECT SUM(no_ar),
                      SUM(no_ar AND publicada_em >= ?),
                      COUNT(DISTINCT CASE WHEN no_ar AND empresa != ''
                                          THEN empresa END),
                      SUM(NOT no_ar)
               FROM vagas""", (corte,)).fetchone()
    except sqlite3.OperationalError:
        return dict(VAZIO)
    return {"total": total or 0, "novas": novas or 0,
            "empresas": empresas or 0, "fora_do_ar": fora or 0}


def contagens(con):
    """Números do site. Baratos: três vêm da coleta, um é consultado.

    Três dos quatro só mudam quando uma coleta termina, então ficam em `meta`.
    O quarto — "publicadas nas últimas 24h" — anda sozinho com o relógio e
    ficaria errado guardado, mas custa 0,1ms: `idx_no_ar_publicada` cobre
    exatamente esse filtro.

    Vale para a home E para o rodapé. Antes a home varria a tabela inteira a
    cada visita, e numa base que não cabe na RAM isso é ida ao disco.
    """
    meta = ler_meta(con)
    if "vagasNoAr" not in meta:
        return contagens_completas(con)   # base nova, ainda sem coleta
    corte = (datetime.now(timezone.utc)
             - timedelta(hours=JANELA_NOVA_HORAS)).isoformat()
    try:
        novas = con.execute(
            "SELECT COUNT(*) FROM vagas WHERE no_ar = 1 AND publicada_em >= ?",
            (corte,)).fetchone()[0]
    except sqlite3.OperationalError:
        novas = 0
    return {
        "total": int(meta.get("vagasNoAr") or 0),
        "novas": novas,
        "empresas": int(meta.get("empresas") or 0),
        "fora_do_ar": int(meta.get("vagasForaDoAr") or 0),
    }
