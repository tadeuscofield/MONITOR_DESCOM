#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ciclo_semanal.py — fecha a semana do diário do descomissionamento.

Um comando só, com a CVM ligada:

  1. lista os snapshots ainda não atestados no histórico;
  2. atesta a ata de cada um em hardware seguro (TEE), com assinatura do
     emissor pedida ao enclave da CVM (finalize --assinar-no-tee, a partir da
     publicação da troca de CVM) e verificação completa; o certificado novo
     tem de ser da chave do enclave;
  3. reverifica cada ata: elo da cadeia, hashes dos arquivos e vínculo do
     quote com a ata (report_data[0:32]);
  4. regenera o site, o que produz a edição da semana e o delta contra a
     edição anterior;
  5. imprime o resumo do que mudou na semana.

Portões (nada de atestação de mentira):
  - com ata pendente, antes de atestar (e também no --dry-run): a ferramenta
    de lote precisa ter --assinar-no-tee, o endereço da CVM precisa estar em
    VERIDIS_CVM_URL ou ~/.veridis/cvm_url, e a chave de operador no caminho
    do verificador; faltando qualquer um, lista o que falta e não emite;
  - se a CVM estiver desligada, o atestador cai em modo local e devolve
    exit 1: este script ABORTA antes de tocar no site;
  - se a verificação de qualquer ata falhar, aborta;
  - se o build do site recusar (número divergente, verificador com falha,
    travessão), aborta e a página antiga continua no lugar.

Uso:
  python ciclo_semanal.py            # ciclo completo
  python ciclo_semanal.py --dry-run  # só mostra o que faria

Sem teste de unidade (declarado). A assinatura no enclave só passa por este
script a partir do primeiro ciclo depois da publicação da troca de CVM.
"""

import argparse
import csv
import datetime
import json
import os
import re
import subprocess
import sys
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
except Exception:
    pass

AQUI = Path(__file__).resolve().parent
RAIZ = AQUI.parent
HISTORICO = AQUI / "historico"
SITE = RAIZ / "site"
CLAUDE = RAIZ.parent
ATESTAR = CLAUDE / "Blockchain-TEE" / "tools" / "atestar_lote.py"
VERIFICADOR = CLAUDE / "DCAP-Offline-Verifier" / "cli.py"
# CVM de produção (desde 05/10/2026): a chave do emissor é derivada dentro dela a partir da chave
# raiz do KMS da plataforma e não fica em arquivo; quem tiver essa raiz deriva a mesma chave fora do
# enclave. Em 05/11/2026 a raiz foi obtida por terceiro, e este app foi migrado depois para a raiz
# nova, da qual a CVM deriva outra chave (as datas e as fontes: DCAP-Offline-Verifier,
# docs/CVM_OPERACAO.md, seções 5d e 5e). O verificador de linha de comando (VERIFICADOR, com que
# este ciclo emite e confere) escolhe a chave pelo compromisso do quote, no registro de emissores
# dele (issuer.py): a nova é a do bloco CHAVE_NOVA_DO_ENCLAVE, e a antiga só passa em certificado
# com carimbo de tempo verificado anterior a 2026-11-04T00:00:00Z e na lista fechada
# (CORTE_TEE_2026, LEGITIMOS_TEE_2026). O site de atestação e o Neptuno cortam a antiga em outra
# data, 2026-11-20T00:00:00Z, cada um com a sua regra (seção 5d). A assinatura do certificado é
# pedida ao enclave (--assinar-no-tee), autorizada pela chave de operador local. A chave offline
# não serve para estes quotes: o verificador a recusaria. A URL da CVM não fica no CÓDIGO deste
# repositório, que é público: é configuração de operação, não parte do método, e ninguém precisa
# dela para verificar um certificado. Não é
# segredo: o identificador da app, que forma o endereço, vai no event log dos certificados
# publicados em carimbo/atestacoes que o trazem (os da CVM antiga trazem o dela). Vem da variável
# VERIDIS_CVM_URL ou do arquivo local abaixo.
CVM_URL_ARQUIVO = Path.home() / ".veridis" / "cvm_url"

# Guarda de produção, um lugar só (Blockchain-TEE/tools/verificador_producao.py):
# emitir e conferir só com o verificador no commit do main, sem alteração.
sys.path.insert(0, str(ATESTAR.parent))
from verificador_producao import (VerificadorForaDeProducao, exigir_producao,  # noqa: E402
                                  mensagem_de_recusa)

ENV = dict(os.environ, PYTHONUTF8="1")


def roda(cmd, cwd=None):
    print(f"    $ {' '.join(str(c) for c in cmd[1:])}")
    r = subprocess.run([str(c) for c in cmd], text=True, env=ENV,
                       cwd=str(cwd) if cwd else None,
                       capture_output=True)
    saida = (r.stdout or "") + (r.stderr or "")
    for linha in saida.strip().splitlines():
        print("      " + linha)
    return r.returncode, saida


def hoje_iso():
    """Data do lote. Vem do relógio local, e só rotula a pasta: nenhuma
    afirmação de data entra no certificado, que não carimba tempo."""
    import datetime
    return datetime.date.today().isoformat()


def endereco_da_cvm():
    """URL da CVM de produção (VERIDIS_CVM_URL, ou o arquivo local), ou "" se não configurada."""
    url = os.environ.get("VERIDIS_CVM_URL", "").strip()
    if not url and CVM_URL_ARQUIVO.is_file():
        url = CVM_URL_ARQUIVO.read_text(encoding="utf-8").strip()
    return url.rstrip("/")


def pre_requisitos_da_assinatura_no_enclave():
    """Lista do que falta para pedir a assinatura ao enclave; vazia = pronto.

    Conferido ANTES de atestar, e também no --dry-run: sem isto, uma ferramenta de lote antiga
    (sem --assinar-no-tee) recusava a opção e a mensagem de aborto culpava a CVM desligada."""
    faltas = []
    if not ATESTAR.is_file():
        faltas.append(f"ferramenta de lote não encontrada em {ATESTAR}")
    else:
        r = subprocess.run([sys.executable, str(ATESTAR), "--help"], text=True, env=ENV,
                           capture_output=True)
        if r.returncode != 0:
            faltas.append(f"a ferramenta de lote não respondeu ao --help (saída {r.returncode})")
        elif "--assinar-no-tee" not in (r.stdout or ""):
            faltas.append(f"a ferramenta de lote em {ATESTAR.parent} não tem --assinar-no-tee "
                          "(publicar o Blockchain-TEE com a troca de CVM antes)")
    if not endereco_da_cvm():
        faltas.append(f"endereço da CVM não configurado (VERIDIS_CVM_URL ou {CVM_URL_ARQUIVO})")
    sys.path.insert(0, str(VERIFICADOR.parent))
    from issuer import DEFAULT_OPERATOR_KEY_PATH      # o mesmo caminho que o cli.py usa
    if not Path(DEFAULT_OPERATOR_KEY_PATH).is_file():
        faltas.append(f"chave de operador ausente em {DEFAULT_OPERATOR_KEY_PATH}")
    return faltas


# Arquivos que uma tentativa que não saiu completa e aceita deixa com o nome NORMAL, e que a
# lista de pendentes, a consolidação da semana e o git tomariam por atestação. Vão para o nome
# -TENTATIVA-FALHA, fora do git (.gitignore). O nome não diz "recusado": a saída 3 do cli.py
# (aceito, mas incompleto) também cai aqui. O PDF vai junto: o site o carimba quando ELE aceita a
# atestação, mas o verificador pode recusar o certificado pelo compose da aplicação, que o site
# não confere.
TENTATIVA_FALHA = (
    ("ata_snapshot-autocontido.json", "ata_snapshot-autocontido-TENTATIVA-FALHA.json"),
    ("ata_snapshot-certificate.pdf", "ata_snapshot-certificate-TENTATIVA-FALHA.pdf"),
)


def separar_tentativa_falha(atestados, motivo):
    """Renomeia os artefatos da tentativa falha em `atestados`; devolve os nomes novos.

    O lote_manifesto.csv (versionado) só ACUMULA linhas, e a da tentativa pode ter saído como
    "autocontido assinado": em vez de apagá-la, acrescenta uma linha dizendo que o ciclo a
    descartou e por quê, para o repositório público não mostrar atestação que não ficou."""
    movidos = []
    for nome, novo in TENTATIVA_FALHA:
        p = atestados / nome
        if p.is_file():
            p.replace(atestados / novo)
            movidos.append(novo)
    manifesto = atestados / "lote_manifesto.csv"
    if manifesto.is_file():
        with open(manifesto, "a", newline="", encoding="utf-8-sig") as f:
            csv.writer(f, delimiter=";").writerow(
                ["ata_snapshot.json", "", "", "", f"DESCARTADO pelo ciclo semanal: {motivo}"])
    return movidos


def origem_da_chave_do_certificado(cert_path):
    """'tee', 'offline' ou None: a chave com que o quote do certificado se compromete, pelo
    registro do verificador (None = quote ilegível ou compromisso fora do registro).

    Depois da troca de CVM, toda ata nova tem de vir da CVM de produção ('tee'). 'offline' aqui
    quer dizer que o site ainda estava na CVM antiga e o servidor assinou com a chave offline
    (ISSUER_SIGNING_KEY, opcional): o lote sai 0 nesse caso, e só esta conferência pega."""
    sys.path.insert(0, str(VERIFICADOR.parent))
    from issuer import compromisso_do_cert, emissor_do_compromisso
    e = emissor_do_compromisso(compromisso_do_cert(json.loads(cert_path.read_text(encoding="utf-8"))))
    return e.origem if e is not None else None


# Linha de etapa do `cli.py --cert` (DCAP-Offline-Verifier, cli.py, _print_result): "[OK ] 1) ...",
# "[FALHOU] 1) ...", "[PARC] 5) <rótulo>: <motivo>" (só a etapa 5) e "[ -- ] <n>) <rótulo>: não
# avaliado". Quais etapas saem depende do certificado: a 6 e a 7 só com collateral, a 8 só com
# carimbo de tempo.
LINHA_DE_ETAPA = re.compile(r"\s*\[(OK |FALHOU|PARC| -- )\] (\d+b?)\) [^:]*(?:: (.*))?")
MARCA_NO_RELATORIO = {"FALHOU": "FALHOU", "PARC": "parcial", " -- ": "não avaliada"}


def rotulo_da_verificacao(codigo, saida):
    """Rótulo da coluna "verificação" do RELATORIO.md, lido da saída do `cli.py --cert`, nunca dos
    campos do certificado: as etapas que não saíram OK, com o motivo que o verificador imprime ao
    lado, e, com código de saída diferente de 0, a linha de recusa. `codigo` None: o verificador não
    rodou, e `saida` diz por quê.

    A linha de recusa é a primeira linha ">>" depois do último separador "====" (o fim do quadro de
    etapas e veredito), ou a primeira linha não vazia quando não há nenhuma ">>" ali (erro de uso,
    formato desconhecido)."""
    if codigo is None:
        return "FALHOU: " + saida
    linhas = saida.splitlines()
    etapas = [m.groups() for m in map(LINHA_DE_ETAPA.fullmatch, linhas) if m]
    fora = [f"etapa {n} {MARCA_NO_RELATORIO[marca]}"
            + (f" ({motivo.strip()})" if motivo and marca != " -- " else "")
            for marca, n, motivo in etapas if marca != "OK "]
    if codigo == 0:
        if not etapas:
            return "aceito (saída 0), sem linha de etapa na saída do verificador"
        if not fora:
            return f"aceito, as {len(etapas)} etapas OK"
        return f"aceito, {len(etapas) - len(fora)} de {len(etapas)} etapas OK; " + "; ".join(fora)
    fim = max((i for i, l in enumerate(linhas) if l.strip() and set(l.strip()) == {"="}), default=-1)
    depois = [l.strip() for l in linhas[fim + 1:] if l.strip()]
    recusa = next((l[2:].strip() for l in depois if l.startswith(">>")),
                  depois[0] if depois else "sem saída")
    return f"FALHOU (saída {codigo}): " + "".join(f + "; " for f in fora) + recusa.rstrip(".")


# Nota do `cli.py --cert`: "   nota: <texto>" (cli.py, _print_result; os textos vêm de verify.py,
# collateral.py, timestamp.py e eventlog.py, e cada nota sai numa linha). Ressalva é a nota em que o
# verificador declara o que não conferiu, não congelou, não avaliou, não executou, não julgou ou não
# afirmou sobre o certificado, com "NÃO" em maiúsculas ou em minúsculas. A nota que relata resultado
# (aceito, reconhecido, conferido no instante do carimbo, "Build NÃO reconhecido", "NÃO distingue a
# causa", "NÃO aceito") não é ressalva, e a linha "ERRO:" (res.errors) não é nota.
LINHA_DE_NOTA = re.compile(r"\s*nota: (.*)")
# Valores que mudam de um certificado para outro dentro do mesmo texto de nota (datas, rodada de
# avaliação do TCB Info, FMSPC, número de eventos): trocados por um marcador para a legenda agrupar
# a mesma nota. O marcador vai entre crases porque a legenda é Markdown, e "<data>" solto seria lido
# como tag HTML.
VALOR_VARIAVEL = (
    (re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})?"),
     "`<data>`"),
    (re.compile(r"(\(tcbEvaluationDataNumber\) )[^,\s]+"), r"\1`<rodada>`"),
    (re.compile(r"(FMSPC )[0-9A-Fa-f]+"), r"\1`<fmspc>`"),
    (re.compile(r"^(event log: )\d+( evento\(s\) não pinado)"), r"\1`<n>`\2"),
)
# As ressalvas que o verificador tem hoje, com o rótulo curto da coluna: (padrão, rótulo), por
# re.match no texto já com os marcadores de VALOR_VARIAVEL; o primeiro que casar vale. A fonte de
# cada uma está ao lado. Nota fora desta lista com "NÃO" maiúsculo seguido de particípio
# (NOTA_COM_RESSALVA, com "foi" ou "foram" no meio ou não) também entra, com o texto até o primeiro
# ": " como rótulo; nota fora da lista sem isso não entra.
RESSALVAS_CONHECIDAS = (
    # verify.py: validade das cadeias (só a variante sem carimbo de tempo válido)
    (r"Validade das cadeias de certificados conferida em `<data>` UTC: instante o relógio de quem "
     r"verifica", "validade das cadeias no relógio de quem verifica"),
    # collateral.py: CRL do PCK, CRL da raiz, janela, rodada do TCB Info, nível de TCB
    (r"CRL assinada pela CA e ancorada na raiz Intel: NÃO", "revogação do cert PCK NÃO avaliada"),
    (r"CRL da raiz Intel NÃO congelada", "CRL da raiz Intel NÃO congelada"),
    (r"Janela de validade do collateral .*NÃO conferida", "janela do collateral NÃO conferida"),
    (r"Informativo, NÃO julgado: rodada .*datas NÃO conferidas",
     "rodada do TCB Info NÃO julgada, datas NÃO conferidas"),
    (r"Informativo, NÃO julgado: rodada ", "rodada do TCB Info NÃO julgada"),
    (r"Nível de TCB NÃO avaliado", "nível de TCB NÃO avaliado, peça recusada"),
    (r"Nível de TCB \(collateral embutido, .*NÃO AVALIADO", "nível de TCB NÃO AVALIADO"),
    # verify.py: etapas não avaliadas em quote não genuíno, falta de collateral, data, nonce
    (r"Assinatura do QE report NÃO avaliada", "assinatura do QE report NÃO avaliada"),
    (r"Amarração da AK NÃO avaliada", "amarração da AK NÃO avaliada"),
    (r"Assinatura do quote NÃO avaliada", "assinatura do quote NÃO avaliada"),
    (r"Atributos do TD NÃO avaliados", "atributos do TD NÃO avaliados"),
    (r"Vínculo do documento NÃO avaliado", "vínculo do documento NÃO avaliado"),
    (r"hash do documento não informado", "hash do documento não informado"),
    (r"event log não avaliado", "event log não avaliado"),
    (r"Identidade do build só vale em quote genuíno", "identidade do build não afirmada"),
    (r"Revogação/TCB NÃO avaliados", "revogação e TCB NÃO avaliados"),
    (r"Sem o collateral da Intel junto", "sem collateral: CRL, TCB e módulo TDX NÃO executados"),
    (r"Data NÃO afirmada", "data NÃO afirmada"),
    (r"carimbo de tempo: nonce NÃO conferido", "nonce do carimbo NÃO conferido"),
    # timestamp.py (prefixo "carimbo de tempo: " posto por verify.py)
    (r"carimbo de tempo: nonce não fornecido: check 4 não executado",
     "nonce não fornecido, check 4 não executado"),
    (r"carimbo de tempo: âncora pinada em .*nenhuma assinatura de elo foi conferida",
     "âncora da ACT sem elo conferido"),
    # eventlog.py (prefixo "event log: " posto por verify.py)
    (r"event log: `<n>` evento\(s\) não pinado\(s\)", "eventos do event log não pinados"),
)
NOTA_COM_RESSALVA = re.compile(r"NÃO (?:foi |foram )?(?i:conferid|congelad|avaliad|executad|julgad|"
                               r"afirmad|verificad)")


def ressalvas_do_verificador(saida):
    """[(rótulo, texto)] das notas de ressalva que o `cli.py --cert` imprimiu sobre um certificado
    (RESSALVAS_CONHECIDAS, ou NOTA_COM_RESSALVA para a que não está na lista), na ordem da saída e
    sem repetir o par. `texto` é a nota como saiu, com os valores de VALOR_VARIAVEL trocados pelo
    marcador. Só lê a saída: sem linha de nota, a lista sai vazia."""
    achadas = []
    for linha in saida.splitlines():
        m = LINHA_DE_NOTA.fullmatch(linha)
        if not m:
            continue
        texto = m.group(1).strip()
        for padrao, marcador in VALOR_VARIAVEL:
            texto = padrao.sub(marcador, texto)
        rotulo = next((r for p, r in RESSALVAS_CONHECIDAS if re.match(p, texto)), None)
        if rotulo is None and NOTA_COM_RESSALVA.search(texto):
            rotulo = texto.split(": ", 1)[0]
        if rotulo is not None and (rotulo, texto) not in achadas:
            achadas.append((rotulo, texto))
    return achadas


def dias_sem_snapshot(historico):
    """(primeiro dia, último dia, dias do calendário entre eles sem nenhum snapshot).

    O dia é a data do nome da pasta (anp_AAAAMMDD_HHMMSSZ): o início da captura em UTC
    (capturar_anp.py, nome da pasta), o mesmo dia que o conferir_carimbo.py conta (captura.inicio_utc).
    Snapshot é pasta com ata_snapshot.json, como na lista de pendentes do main. Não diz por que um
    dia ficou sem snapshot."""
    dias = set()
    for d in historico.iterdir():
        m = re.fullmatch(r"anp_(\d{8})_\d{6}Z", d.name)
        if m and d.is_dir() and (d / "ata_snapshot.json").is_file():
            dias.add(datetime.datetime.strptime(m.group(1), "%Y%m%d").date())
    if not dias:
        return None, None, []
    primeiro, ultimo = min(dias), max(dias)
    serie = (primeiro + datetime.timedelta(days=i) for i in range((ultimo - primeiro).days + 1))
    return primeiro, ultimo, [x for x in serie if x not in dias]


def titulo(n, txt):
    print(f"\n[{n}] {txt}")
    print("-" * 72)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    if not HISTORICO.is_dir():
        print("histórico não existe: nada a fazer"); return 2

    todos = sorted(d for d in HISTORICO.iterdir() if d.is_dir()
                   and (d / "ata_snapshot.json").is_file())
    pendentes = [d for d in todos
                 if not (d / "ATESTADOS" / "ata_snapshot-autocontido.json").is_file()]

    titulo(1, f"Snapshots no histórico: {len(todos)} · sem atestação: {len(pendentes)}")
    for d in pendentes:
        print(f"    pendente: {d.name}")
    if not pendentes:
        print("    tudo já atestado. Sigo direto para o site.")

    # O verificador assina (passo 2) e confere (passo 4b): sem ele no main, nada roda.
    try:
        commit = exigir_producao(VERIFICADOR)
        print(f"    verificador: no main ({commit}), pronto para emitir")
    except VerificadorForaDeProducao as e:
        print("\n" + mensagem_de_recusa(e))
        return 1

    if pendentes:
        faltas = pre_requisitos_da_assinatura_no_enclave()
        for f in faltas:
            print(f"    FALTA: {f}")
        if faltas:
            print("\nNada foi emitido: a assinatura no enclave não tem como acontecer.")
            return 1
        print("    assinatura no enclave: ferramenta, endereço da CVM e chave de operador presentes")

    if a.dry_run:
        print("\n--dry-run: parando aqui.")
        return 0

    # ---------------------------------------------------------- 2. atestar
    if pendentes:
        if not ATESTAR.is_file():
            print(f"FALHA: atestador não encontrado em {ATESTAR}"); return 1
        titulo(2, "Atestação em hardware (a CVM precisa estar LIGADA)")
        for d in pendentes:
            print(f"  {d.name}")
            código, saida = roda([sys.executable, ATESTAR,
                                  d / "ata_snapshot.json",
                                  "--out", d / "ATESTADOS",
                                  "--finalize", "--assinar-no-tee", endereco_da_cvm(),
                                  "--verificador", VERIFICADOR])
            if código != 0 or "MODO LOCAL" in saida.upper():
                # O --finalize grava o certificado ANTES de o portão do verificador recusá-lo.
                # Deixado com o nome normal, a rodada seguinte trataria esta ata como atestada
                # (a lista de pendentes olha só a existência do arquivo) e o publicaria.
                for nome in separar_tentativa_falha(d / "ATESTADOS", "atestação ou assinatura não saiu completa e aceita"):
                    print(f"    da tentativa, renomeado para {nome}")
                print("\nABORTADO: a atestação ou a assinatura não saiu completa e aceita.")
                print("A causa está na saída acima. Causas possíveis: CVM veridis-tee-producao")
                print("desligada, site ainda apontando para a CVM antiga, chave de operador")
                print("recusada pelo enclave, o verificador recusando o certificado, ou o")
                print("certificado aceito mas incompleto (sem collateral ou sem carimbo de tempo).")
                print("Nada foi publicado, e esta ata continua pendente.")
                return 1
            cert = d / "ATESTADOS" / "ata_snapshot-autocontido.json"
            if not cert.is_file():
                for nome in separar_tentativa_falha(d / "ATESTADOS", "certificado assinado não apareceu"):
                    print(f"    da tentativa, renomeado para {nome}")
                print(f"\nABORTADO: certificado assinado não apareceu em {cert}")
                return 1
            origem = origem_da_chave_do_certificado(cert)
            if origem != "tee":
                motivo = ("certificado da chave guardada fora do ambiente: o site ainda está na CVM antiga"
                          if origem == "offline" else
                          "quote ilegível ou compromisso fora do registro do verificador")
                for nome in separar_tentativa_falha(d / "ATESTADOS", motivo):
                    print(f"    da tentativa, renomeado para {nome}")
                print("\nABORTADO: o certificado não é da chave do enclave da CVM de produção")
                print(f"({motivo}). Esta ata continua pendente.")
                return 1

    # ------------------------------------------------------- 3. verificar
    titulo(3, "Verificação das atas (cadeia, hashes e vínculo do quote)")
    for d in sorted(x for x in HISTORICO.iterdir() if x.is_dir()):
        cert = d / "ATESTADOS" / "ata_snapshot-autocontido.json"
        cmd = [sys.executable, AQUI / "verificar_snapshot.py", d]
        if cert.is_file():
            cmd.append(cert)
        código, saida = roda(cmd)
        if código != 0:
            print(f"\nABORTADO: verificação falhou em {d.name}")
            return 1

    # ------------------------------------------------- 4. regenerar o site
    titulo(4, "Regeneração do site (recomputa tudo e produz a edição)")
    código, saida = roda([sys.executable, SITE / "gerar_site.py"], cwd=SITE)
    if código != 0:
        print("\nABORTADO: o build recusou. A página anterior continua no lugar.")
        return 1

    # ------------------------------------- 4b. pasta da semana + DCAP completo
    titulo("4b", "Consolidação da semana e verificação completa (cli.py --cert)")
    semana = RAIZ / "carimbo" / "atestacoes" / f"semana_{hoje_iso()}"
    semana.mkdir(parents=True, exist_ok=True)
    linhas_rel, tudo_ok = [], True
    for d in sorted(x for x in HISTORICO.iterdir() if x.is_dir()):
        cert = d / "ATESTADOS" / "ata_snapshot-autocontido.json"
        if not cert.is_file():
            continue
        destino = semana / f"{d.name}-autocontido.json"
        destino.write_bytes(cert.read_bytes())
        pdf = d / "ATESTADOS" / "ata_snapshot-certificate.pdf"
        if pdf.is_file():
            (semana / f"{d.name}-certificado.pdf").write_bytes(pdf.read_bytes())

        # O código de saída do `cli.py --cert` decide se o lote passa; o rótulo do relatório, as
        # ressalvas e o frescor saem do que o verificador imprimiu, não dos campos do certificado.
        if VERIFICADOR.is_file():
            código, saida = roda([sys.executable, VERIFICADOR, "--cert", destino])
            ok = código == 0
        else:
            código, ok, saida = None, False, "verificador DCAP não encontrado"
        tudo_ok &= ok
        c = json.loads(destino.read_text(encoding="utf-8"))
        tcb = ""
        for linha in saida.splitlines():
            if "FRESCOR DE TCB" in linha:
                tcb = linha.split(":")[-1].strip()
        linhas_rel.append((d.name, (c.get("document_hash") or "").removeprefix("0x"),
                           rotulo_da_verificacao(código, saida),
                           None if código is None else ressalvas_do_verificador(saida),
                           tcb or ("não informado pelo verificador" if "collateral" in c
                                   else "não congelado"),
                           pdf.is_file()))

    if linhas_rel:
        rel = [f"# Atestação da semana, lote de {hoje_iso()}", "",
               f"Snapshots atestados: {len(linhas_rel)}", "",
               "| snapshot | sha256 da ata | verificação | ressalvas do verificador | frescor | certificado PDF |",
               "|---|---|---|---|---|---|"]
        celula = lambda s: s.replace("|", "\\|")   # texto do verificador, dentro da tabela
        # legenda: rótulo -> (certificados com ele, textos distintos), na ordem em que aparece
        legenda = {}
        for nome, h, v, ress, tcb, tem_pdf in linhas_rel:
            rotulos = list(dict.fromkeys(r for r, _ in ress or []))
            for r, texto in ress or []:
                legenda.setdefault(r, [set(), []])
                legenda[r][0].add(nome)
                if texto not in legenda[r][1]:
                    legenda[r][1].append(texto)
            col = ("o verificador não rodou" if ress is None
                   else "; ".join(rotulos) or "nenhuma declarada")
            rel.append(f"| `{nome}` | `{h[:16]}…` | {celula(v)} | {celula(col)} | {celula(tcb)} | "
                       f"{'sim' if tem_pdf else 'não'} |")
        rel += ["", "Coluna \"verificação\": o que o `cli.py --cert` do DCAP-Offline-Verifier imprimiu sobre",
                "o certificado desta pasta, rodado sem rede (o collateral do fabricante e o carimbo de",
                "tempo, quando existem, vêm embutidos no certificado). \"aceito\" é saída 0; \"FALHOU\" é",
                "qualquer outra, com a linha de recusa do verificador. As etapas são as que ele numera:",
                "1 a 4b, a cadeia PCK até a raiz Intel pinada, as assinaturas do QE Report e do quote, a",
                "identidade do Quoting Enclave e os atributos do TD; 5, o sistema reconhecido (pino de",
                "medição ou event log); 6 e 7, só com collateral, a revogação e o nível de TCB; 8, só com",
                "carimbo de tempo, o carimbo RFC 3161 sobre o quote. Além das etapas, a saída 0 exige,",
                "entre outras conferências do portão do verificador, a assinatura do emissor com a chave",
                "que o compromisso do quote aponta, o vínculo do quote com o hash da ata e, para a chave",
                "antiga do enclave, carimbo de tempo verificado anterior a 2026-11-04T00:00:00Z e a lista",
                "fechada. Etapa 5 parcial: a imagem-base é a de um build pinado e só o RTMR3 (aplicação)",
                "difere do pino. Para a chave guardada fora do ambiente, a etapa 5 é relato e não decide",
                "a saída; para a chave do enclave, a saída 0 exige a etapa 5 OK.", "",
                "Coluna \"ressalvas do verificador\": as notas em que o `cli.py --cert` declarou o que não",
                "conferiu, não congelou, não avaliou, não executou, não julgou ou não afirmou sobre o",
                "certificado daquela linha, com \"NÃO\" em maiúsculas ou em minúsculas (inclusive a validade",
                "das cadeias conferida no relógio de quem verifica, por falta de carimbo de tempo válido),",
                "transcritas por um rótulo curto. Nota que relata resultado (aceito, reconhecido, \"Build",
                "NÃO reconhecido\") não entra: o resultado está na coluna \"verificação\". Abaixo, cada",
                "rótulo, quantos certificados desta pasta trouxeram a nota e o texto dela como o verificador",
                "imprimiu, com o marcador `<data>`, `<rodada>`, `<fmspc>` ou `<n>` no lugar do valor que",
                "muda de um certificado para outro e que a saída de cada um traz.", ""]
        if not legenda:
            rel.append("Nenhum certificado desta pasta trouxe nota desse tipo.")
        for r, (nomes, textos) in legenda.items():
            if len(textos) == 1:
                rel.append(f"- **{r}** ({len(nomes)} certificado(s)): {textos[0]}")
            else:
                rel.append(f"- **{r}** ({len(nomes)} certificado(s)), com estes textos:")
                rel += [f"  - {t}" for t in textos]
        rel += ["", "Reexecutar a qualquer momento:", "",
                "```", f"python <verificador>\\cli.py --cert semana_{hoje_iso()}\\<arquivo>-autocontido.json", "```"]
        primeiro, ultimo, faltam = dias_sem_snapshot(HISTORICO)
        if primeiro is not None:
            lista = ", ".join(x.isoformat() for x in faltam) or "nenhum"
            rel += ["", "## Dias sem snapshot", "",
                    f"Série de {primeiro.isoformat()} a {ultimo.isoformat()}, pela data UTC no nome de "
                    "cada pasta de carimbo/historico (o início da captura). Dias do calendário sem "
                    f"nenhum snapshot: {lista}."]
            print(f"    dias sem snapshot de {primeiro.isoformat()} a {ultimo.isoformat()}: {lista}")
        (semana / "RELATORIO.md").write_text("\n".join(rel) + "\n", encoding="utf-8")
        print(f"    pasta da semana: {semana}")
        print(f"    {len(linhas_rel)} certificado(s) consolidado(s) · "
              f"{'todos verificados' if tudo_ok else 'ALGUM FALHOU'}")
        if not tudo_ok:
            print("\nABORTADO: verificação DCAP falhou em algum certificado.")
            return 1

    # ------------------------------------------- 4c. planilha do diário
    titulo("4c", "Planilha do diário, regerada do registro")
    código, saida = roda([sys.executable, RAIZ / "gerar_planilha.py"], cwd=RAIZ)
    if código != 0:
        print("\nABORTADO: a planilha não pôde ser gerada.")
        return 1

    # ------------------------------------------------------ 5. o que mudou
    titulo(5, "Edição da semana")
    edicoes = sorted((SITE / "edicoes").glob("ed_*.json"))
    if not edicoes:
        print("    nenhuma edição gerada"); return 1
    ed = json.loads(edicoes[-1].read_text(encoding="utf-8"))
    print(f"    snapshot   : {ed['snapshot']}")
    print(f"    ata sha256 : {ed['ata_sha256'][:16]}…")
    print(f"    offshore   : {ed['total_offshore']}"
          f"  ·  aguardando descomissionamento: {ed['ciclo']['aguarda_descom']}"
          f"  ·  em descomissionamento: {ed['ciclo']['em_descom']}")
    print(f"    processos  : {ed['pdi_aprovados']} PDI aprovados"
          f"  ·  {ed['rdi_aprovados']} RDI aprovados")
    delta = ed.get("delta") or {}
    mudou = {k: v for k, v in delta.items() if v}
    if not delta:
        print("\n    Primeira edição: esta é a linha de base da série.")
    elif not mudou:
        print(f"\n    Nenhuma mudança contra {ed.get('delta_contra', 'a edição anterior')}.")
        print("    Semana sem movimento no painel também é dado, e entra na série.")
    else:
        print(f"\n    Mudanças contra {ed.get('delta_contra', 'a edição anterior')}:")
        for k, v in sorted(mudou.items()):
            print(f"      {k:<28} {v:+d}")

    print("\nCiclo fechado. Pode desligar a CVM.")
    print("Se for publicar, a página do Brasil regenerada está em site\\brazil\\index.html (a raiz é o mapa global)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
