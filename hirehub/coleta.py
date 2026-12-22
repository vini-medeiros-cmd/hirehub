"""Orquestrador da coleta: roda todos os conectores e grava o resultado.

Duas garantias moldam este arquivo:

  1. Uma fonte que falha não derruba as outras. Cada conector roda dentro do
     seu próprio try, e o erro vai para a tabela `fontes` — que é o que a
     página /status mostra. Um scraping quebrado vira um aviso no site, não uma
     coleta perdida.

  2. O carimbo de "no ar" só é gravado no FIM. Marcar antes deixaria o
     catálogo inteiro fora do ar durante os minutos da coleta, e
     permanentemente se o processo morresse no meio.
"""
import os
import time
from datetime import datetime, timezone

from . import config, db, fontes, net, texto


_saida_viva = True


def log(msg):
    """Escreve no log, e desiste em silêncio se a saída padrão morreu.

    Sem isto, uma saída fechada derruba a coleta pelo caminho mais confuso
    possível: o `print` estoura BrokenPipeError DENTRO do try de uma fonte, e o
    orquestrador registra "InfoJobs: falha na última coleta — BrokenPipeError"
    na página /status. A fonte não falhou; quem morreu foi o log.

    Acontece de verdade e sem nada de exótico: basta um `coletar.py | head`, ou
    o terminal fechar durante uma execução manual. E não é motivo para parar de
    coletar — o que importa é o banco, não o texto na tela. A flag garante que
    a tentativa aconteça uma vez só, em vez de uma exceção por linha.
    """
    global _saida_viva
    if not _saida_viva:
        return
    try:
        print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)
    except (BrokenPipeError, ValueError, OSError):
        _saida_viva = False


def _travar():
    """Impede duas coletas simultâneas.

    Lock por PID, não por existência de arquivo: se o processo for morto sem
    conseguir limpar, o arquivo fica para trás e travaria todas as execuções
    seguintes — a coleta pararia sozinha e em silêncio.
    """
    config.CACHE_DIR.mkdir(parents=True, exist_ok=True)
    if config.LOCK.exists():
        try:
            pid = int(config.LOCK.read_text().strip())
        except (ValueError, OSError):
            pid = None
        if pid and pid != os.getpid() and _vivo(pid):
            return False
    config.LOCK.write_text(str(os.getpid()))
    return True


def _vivo(pid):
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _destravar():
    try:
        if config.LOCK.exists() and config.LOCK.read_text().strip() == str(os.getpid()):
            config.LOCK.unlink()
    except OSError:
        pass


def _intervalo(fonte, cfg):
    """Horas mínimas entre duas coletas desta fonte."""
    return int((cfg.get("intervalo_por_fonte") or {}).get(
        fonte.id, cfg["intervalo_horas"]))


def _horas_ate(fonte, cfg, linha):
    """Quanto falta para esta fonte poder ser coletada de novo. 0 = pode agora.

    Existe para uma fonte ter cadência própria sem precisar de um agendador
    separado: a rodada continua sendo de 6 em 6 horas e cada fonte decide se
    participa. Uma fonte adiada não é tocada — nem o `ultimo_ok` dela, o que
    mantém as vagas dela no ar (ver db.NO_AR).
    """
    intervalo = _intervalo(fonte, cfg)
    if intervalo <= cfg["intervalo_horas"] or not linha:
        return 0
    ultima = linha.get("ultima_coleta")
    if not ultima:
        return 0
    try:
        quando = datetime.fromisoformat(str(ultima).replace("Z", "+00:00"))
    except ValueError:
        return 0
    passadas = (datetime.now(timezone.utc) - quando).total_seconds() / 3600
    # Meia hora de folga: as rodadas do systemd têm RandomizedDelaySec de até
    # 5 min, e sem a folga uma rodada que chegasse 2 minutos adiantada adiaria
    # a fonte por um ciclo inteiro.
    return max(0.0, intervalo - passadas - 0.5)


def _teto(do_conector, global_):
    """Menor entre o teto da fonte e o global. None na fonte = usa o global.

    `is not None`, e não `or`: com `or`, o valor 0 era tratado como "não
    definido" e caía no global — então era impossível uma fonte dizer "zero".
    É exatamente o que a Vagas.com.br precisa dizer sobre enriquecimento.
    """
    return global_ if do_conector is None else min(global_, do_conector)


def _threads_de(fonte, cfg):
    """O teto da fonte vale para a coleta também, não só para o enriquecimento.

    Estava só no enriquecimento, e isso fazia a Vagas.com.br — limitada a 2
    threads justamente por ter respondido 429 — varrer a listagem a 6. O
    conector pedia cuidado numa etapa e era ignorado na outra.
    """
    return _teto(fonte.threads, cfg["threads"])


# Vagas acumuladas em memória antes de ir para o banco.
#
# Existe porque a memória virou o limite real: com `gupy_termos` configurado, a
# Gupy passou de 10.000 para 43.000 vagas e o pico da coleta foi de 203 MB para
# mais de 540 — perto demais do `MemoryMax` de 768 MB da unidade systemd, e de
# um OOM na VPS de 945 MB. Gravar de 2.000 em 2.000 desliga o crescimento: o
# pico passa a depender do lote, não do tamanho do acervo.
LOTE_GRAVACAO = 2000


def _coletar_fonte(con, fonte, cfg, carimbo):
    inicio = time.time()
    prefixo = lambda msg: log(f"  {fonte.nome}: {msg}")
    # O ritmo acompanha a fonte pelo cfg: o conector repassa para em_paralelo
    # sem precisar conhecer o orquestrador.
    cfg = {**cfg, "threads": _threads_de(fonte, cfg),
           "ritmo": net.Ritmo(fonte.req_por_segundo)}
    try:
        # `coletar` pode devolver lista ou gerador. Consumir em lotes funciona
        # para os dois, e só quem devolve gerador colhe o ganho de memória.
        total, novas, lote = 0, 0, []
        for vaga in fonte.coletar(cfg, prefixo):
            if not (vaga.get("link") and vaga.get("titulo")):
                continue
            lote.append(vaga)
            if len(lote) >= LOTE_GRAVACAO:
                novas += db.salvar(con, lote, carimbo)
                total += len(lote)
                lote = []
        if lote:
            novas += db.salvar(con, lote, carimbo)
            total += len(lote)

        duracao = time.time() - inicio
        db.anotar_fonte(
            con, fonte.id, fonte.nome, ultima_coleta=carimbo, ultimo_ok=carimbo,
            vagas=total, novas=novas, duracao=duracao, erro=None,
            cobertura_completa=int(fonte.cobertura_completa),
        )
        log(f"  {fonte.nome}: {total} vagas ({novas} novas) em {duracao:.0f}s")
        return novas
    except BrokenPipeError:
        # Nunca é culpa da fonte: é a saída do processo que sumiu. Registrar
        # isso como falha da plataforma mancharia a página /status com um erro
        # que não tem nada a ver com ela. Sobe e deixa a execução terminar.
        raise
    except Exception as erro:
        db.anotar_fonte(
            con, fonte.id, fonte.nome, ultima_coleta=carimbo,
            vagas=0, novas=0, duracao=time.time() - inicio,
            erro=f"{type(erro).__name__}: {erro}"[:300],
        )
        log(f"  {fonte.nome}: FALHOU — {type(erro).__name__}: {erro}")
        return 0


# Detalhes buscados entre uma gravação e a próxima. Um backfill de milhares de
# vagas leva dezenas de minutos, e gravar só no fim significaria perder tudo se
# o processo morresse no meio. Também é o que dá progresso visível no log.
LOTE_DETALHES = 250


def _enriquecer(con, fonte, cfg):
    """Completa as vagas cuja listagem não trouxe descrição.

    Tem teto por execução de propósito: são milhares de requisições e nenhuma
    rodada pode se arrastar por horas. O cache é o próprio banco, então cada
    execução avança de onde a anterior parou e o acervo converge sozinho.
    """
    if not fonte.detalhar:
        return 0
    teto = _teto(fonte.detalhes_por_execucao, cfg["detalhes_por_execucao"])
    if teto <= 0:
        return 0   # fonte pediu para não ser enriquecida; ver o conector
    pendentes = db.pendentes_detalhe(con, fonte.id, teto)
    if not pendentes:
        return 0

    # A origem pediu para esperar (429) e a espera ainda não venceu. Insistir a
    # cada 6 horas contra quem já disse não é falta de educação e não adianta.
    if (falta := db.horas_bloqueada(con, fonte.id)) > 0:
        log(f"  {fonte.nome}: enriquecimento em espera por mais ~{falta:.0f}h "
            f"(a origem respondeu 429)")
        return 0

    threads = _threads_de(fonte, cfg)
    log(f"  {fonte.nome}: buscando detalhe de {len(pendentes)} vagas"
        + (f" ({threads} threads)" if threads != cfg["threads"] else ""))

    gravados, falhas = 0, 0
    for inicio in range(0, len(pendentes), LOTE_DETALHES):
        lote = pendentes[inicio:inicio + LOTE_DETALHES]
        resultados = net.em_paralelo(
            lambda v: (v["id"], fonte.detalhar(v)), lote, threads,
            ritmo=net.Ritmo(fonte.req_por_segundo))

        # A distinção que dá sentido ao contrato de `detalhar`:
        #   dict  = "busquei; isto é o que existe" (pode ser descrição vazia)
        #   None  = "não consegui buscar" — transitório, tenta na próxima
        # Gravar o None marcaria a vaga como já tentada e ela nunca mais seria
        # enriquecida. Foi assim que 946 vagas ficaram sem descrição para
        # sempre depois de um 429 da Cloudflare: o erro passou por sucesso.
        obtidos = [r for r in resultados if r and r[1] is not None]
        falhas += len(lote) - len(obtidos)
        gravados += db.gravar_detalhes(con, obtidos)

        # Uma fonte que começou a recusar não melhora insistindo: para e deixa
        # o resto para a próxima execução.
        if len(obtidos) == 0 and len(lote) >= LOTE_DETALHES:
            log(f"  {fonte.nome}: lote inteiro falhou — interrompendo "
                f"(a origem pode estar limitando; o resto fica para a próxima)")
            break
        if len(pendentes) > LOTE_DETALHES:
            log(f"    {gravados}/{len(pendentes)}")

    # Se a origem devolveu 429 durante o lote, guarda a espera no banco. Cada
    # coleta é um processo novo: em memória, a espera se perderia e a rodada
    # das 6 horas seguintes voltaria a bater na mesma porta.
    if ate := net.limite_de(pendentes[0]["link"]):
        db.anotar_fonte(con, fonte.id, fonte.nome,
                        bloqueado_ate=datetime.fromtimestamp(
                            ate, timezone.utc).isoformat())

    log(f"  {fonte.nome}: {gravados} detalhes gravados"
        + (f", {falhas} não obtidos (serão tentados de novo)" if falhas else ""))
    return gravados


def executar(apenas=None):
    inicio = time.time()
    cfg = config.carregar()
    carimbo = texto.agora_iso()

    if not _travar():
        log("Outra coleta já está em andamento. Saindo.")
        return False

    try:
        con = db.abrir()
        pedidas = [f for f in fontes.todas() if not apenas or f.id in apenas]

        # Pedir a fonte pelo nome na linha de comando ignora o intervalo: é uma
        # execução manual, e quem digitou `coletar.py solides` quer a Sólides
        # agora, não daqui a 19 horas.
        estado = {f["id"]: f for f in db.status_fontes(con)}
        escolhidas, adiadas = [], []
        for fonte in pedidas:
            faltam = 0 if apenas else _horas_ate(fonte, cfg, estado.get(fonte.id))
            (adiadas if faltam > 0 else escolhidas).append((fonte, faltam))

        log(f"Coletando de {len(escolhidas)} fontes: "
            + ", ".join(f.nome for f, _ in escolhidas))
        for fonte, faltam in adiadas:
            log(f"  {fonte.nome}: adiada, próxima em ~{faltam:.0f}h "
                f"(intervalo próprio de {_intervalo(fonte, cfg)}h)")

        escolhidas = [f for f, _ in escolhidas]
        total_novas = sum(_coletar_fonte(con, f, cfg, carimbo) for f in escolhidas)

        log("Enriquecendo descrições...")
        for fonte in escolhidas:
            _enriquecer(con, fonte, cfg)

        removidas = db.podar(con, cfg["esquecer_apos_dias"])

        # Só agora, com todas as fontes encerradas, dá para saber o que saiu do
        # ar: o marco de cada fonte é o `ultimo_ok` que ela acabou de gravar.
        # Recalcular aqui é o que permite as consultas lerem uma coluna em vez
        # de avaliar um predicado caro em toda visita ao site.
        fora = db.atualizar_no_ar(con)

        # Só agora, com a coleta concluída, este carimbo passa a valer como "o
        # que está no ar". Ver o comentário no topo do arquivo.
        db.gravar_meta(
            con,
            ultimaColetaOk=carimbo,
            geradoEm=carimbo,
            novasUltimaExecucao=total_novas,
            duracaoSegundos=round(time.time() - inicio),
            intervaloHoras=cfg["intervalo_horas"],
        )

        # Contado aqui, uma vez, para o rodapé do site não varrer a base a cada
        # página só para imprimir um número. Ver db.contagens_rapidas().
        contagens = db.contagens_completas(con)
        db.gravar_meta(con, vagasNoAr=contagens["total"],
                       vagasForaDoAr=contagens["fora_do_ar"],
                       empresas=contagens["empresas"])

        no_banco = con.execute("SELECT COUNT(*) FROM vagas").fetchone()[0]
        con.execute("VACUUM")
        # Logo DEPOIS do VACUUM, que é justamente quem enche o WAL: sem isto o
        # arquivo fica do tamanho do banco e a próxima leitura da `meta` custa
        # 20 segundos. Ver db.drenar_wal().
        frames, _ = db.drenar_wal(con)
        if frames < 0:
            log("  WAL não drenado: havia leitor ocupando o banco")
        con.close()

        tamanho = config.BANCO.stat().st_size / 1048576
        log(f"Base: {no_banco} vagas ({contagens['total']} no ar, "
            f"{contagens['fora_do_ar']} fora) · {total_novas} novas · "
            f"{removidas} removidas · {tamanho:.1f} MB · {time.time() - inicio:.0f}s")
        return True
    finally:
        _destravar()
