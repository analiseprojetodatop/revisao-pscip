#!/usr/bin/env python3
"""Análise automática de PSCIP que para no meio (limite de uso do Claude ou erro do serviço).

  limite.py parou      gancho StopFailure: guarda o que já foi feito em andamento.zip na pasta "Nª Análise" do Drive
                       e grava no analise_auto.json o estado "limite" (com a hora em que o limite volta) ou "erro".
  limite.py restaurar  na retomada: traz o andamento.zip de volta e diz quais skills já terminaram.

Só age na tarefa automática (disparo "analise-pscip-disparo/1"). Nunca mostra o token do Drive nem a chave.
"""
import datetime as dt
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import time
import zipfile

FORMATO = 'analise-pscip-disparo/1'
API = 'https://www.googleapis.com/drive/v3/files'
ENVIO = 'https://www.googleapis.com/upload/drive/v3/files'
ANDAMENTO = 'andamento.zip'
COMPARACAO = 'alteracoes_retorno.json'   # feito pelo LEO antes de cada disparo do retorno; não é documento do projetista
DISPARO, TOKEN = '/tmp/disparo.json', '/tmp/token'
MAIOR = 5 * 1024 * 1024          # arquivo maior que isto não vai (extrações se refazem sem gastar o limite)
IMAGENS = ('.png', '.jpg', '.jpeg', '.pdf', '.dwf', '.dwfx', '.w2d', '.zip', '.tif', '.bmp')


def trabalho():
    return next((p for p in (os.environ.get('PSCIP_TRABALHO'), '/home/claude/processo', 'processo') if p and os.path.isdir(p)), None)


# ---------- disparo ----------
def objetos(texto, marca):
    """Objetos JSON que contêm a marca, achados dentro de um texto qualquer."""
    for m in re.finditer(re.escape(marca), texto):
        ini = texto.rfind('{', 0, m.start())
        if ini >= 0:
            try:
                yield json.JSONDecoder().raw_decode(texto[ini:])[0]
            except ValueError:
                pass


def textos(x):
    if isinstance(x, str):
        yield x
    elif isinstance(x, (dict, list)):
        for v in (x.values() if isinstance(x, dict) else x):
            yield from textos(v)


def linhas(transcricao):
    try:
        with open(transcricao, encoding='utf-8', errors='replace') as f:
            for linha in f:
                try:
                    yield json.loads(linha)
                except ValueError:
                    pass
    except (OSError, TypeError):
        pass


def valido(d):
    return isinstance(d, dict) and d.get('formato') == FORMATO and d.get('pasta_id') and d.get('protocolo')


def ler_disparo(transcricao=None):
    try:
        with open(DISPARO, encoding='utf-8') as f:
            d = json.load(f)
        if valido(d):
            return d
    except (OSError, ValueError):
        pass
    # a análise pode parar antes de gravar o disparo.json: ele está no pedido, no começo da conversa
    for n, x in enumerate(linhas(transcricao)):
        if n > 60:
            break
        if x.get('type') == 'assistant':
            break
        for t in textos(x):
            for d in objetos(t, FORMATO):
                if valido(d):
                    return d
    return None


# ---------- Drive ----------
class Drive:
    def __init__(self, d):
        self.d = d
        self.token = d.get('drive_token', '')
        try:
            with open(TOKEN, encoding='utf-8') as f:
                self.token = f.read().strip() or self.token
        except OSError:
            pass

    def _curl(self, url, metodo='GET', corpo=None, tipo=None, auth=True):
        # cabeçalhos pela entrada padrão, para o token não aparecer na lista de processos
        conf = [f'url = "{url}"', f'request = "{metodo}"'] if auth else [f'url = "{url}"']
        if auth:
            conf.append(f'header = "Authorization: Bearer {self.token}"')
        if tipo:
            conf.append(f'header = "Content-Type: {tipo}"')
        arq = None
        try:
            if corpo is not None:
                arq = f'/tmp/leo-envio-{os.getpid()}'
                with open(arq, 'wb') as f:
                    f.write(corpo)
                conf.append(f'data-binary = "@{arq}"')
            r = subprocess.run(['curl', '-sSL', '--max-time', '40', '-w', '\n%{http_code}', '-K', '-'],
                               input='\n'.join(conf).encode(), capture_output=True)
        finally:
            if arq and os.path.exists(arq):
                os.remove(arq)
        dados, _, cod = r.stdout.rpartition(b'\n')
        return int(cod or 0), dados

    def renovar(self):
        pedido = json.dumps({'acao': 'token', 'chave': self.d.get('chave')}).encode()
        _, dados = self._curl(self.d.get('ponte_url', ''), corpo=pedido, tipo='text/plain', auth=False)
        try:
            self.token = json.loads(dados).get('token') or self.token
        except ValueError:
            pass

    def pedir(self, url, metodo='GET', corpo=None, tipo=None):
        for tentativa in range(3):
            cod, dados = self._curl(url, metodo, corpo, tipo)
            if 200 <= cod < 300:
                return dados
            if cod == 401:
                self.renovar()
            elif tentativa < 2:
                time.sleep(2)
        raise RuntimeError(f'Drive respondeu {cod}')

    def listar(self, pasta):
        q = f"'{pasta}' in parents and trashed=false".replace("'", '%27').replace(' ', '%20').replace('=', '%3D')
        url = f'{API}?q={q}&fields=files(id,name,md5Checksum)&pageSize=200&supportsAllDrives=true&includeItemsFromAllDrives=true'
        return json.loads(self.pedir(url))['files']

    def baixar(self, id_):
        return self.pedir(f'{API}/{id_}?alt=media&supportsAllDrives=true')

    def gravar(self, nome, dados, tipo, id_=None, props=None):
        meta = {'properties': props} if props else {}
        if not id_:
            meta.update(name=nome, parents=[self.d['pasta_id']])
        lim = 'leo' + hashlib.md5(dados).hexdigest()
        corpo = (f'--{lim}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n{json.dumps(meta)}\r\n'
                 f'--{lim}\r\nContent-Type: {tipo}\r\n\r\n').encode() + dados + f'\r\n--{lim}--'.encode()
        self.pedir(f"{ENVIO}{'/' + id_ if id_ else ''}?uploadType=multipart&supportsAllDrives=true&fields=id",
                   'PATCH' if id_ else 'POST', corpo, f'multipart/related; boundary={lim}')


# ---------- andamento ----------
def concluidas(dir_):
    """Skills cujo último registro no log é "fim" e que gravaram a saída ou as pendências."""
    ultimo = {}
    for x in linhas(os.path.join(dir_, 'log_execucao.jsonl')):
        if isinstance(x, dict) and x.get('skill'):
            ultimo[x['skill']] = x.get('evento')
    pasta = os.path.join(dir_, 'saidas')
    saidas = os.listdir(pasta) if os.path.isdir(pasta) else []
    tem = lambda s: os.path.exists(os.path.join(dir_, f'pend_{s}.json')) or any(n.endswith(f'_{s}.md') for n in saidas)
    return [s for s, e in ultimo.items() if e == 'fim' and tem(s)]


def entrada(drive):
    return {f['name']: f.get('md5Checksum') for f in drive.listar(drive.d['entrada_id'])}


def analisados(drive):
    """md5 dos documentos que esta análise baixou. Não vale o que está no Drive agora: alguém pode ter trocado no meio."""
    for p in (os.environ.get('PSCIP_ENTRADA'), f"/tmp/proc/{drive.d['protocolo']}"):
        if p and os.path.isdir(p):
            r = {}
            for n in os.listdir(p):
                if os.path.isfile(os.path.join(p, n)):
                    with open(os.path.join(p, n), 'rb') as f:
                        r[n] = hashlib.md5(f.read()).hexdigest()
            return r
    return entrada(drive)


def empacotar(dir_, drive, feitas):
    b = io.BytesIO()
    with zipfile.ZipFile(b, 'w', zipfile.ZIP_DEFLATED) as z:
        z.writestr('andamento.json', json.dumps({
            'formato': 'andamento-pscip/1', 'protocolo': drive.d['protocolo'], 'analise_n': drive.d.get('analise_n'),
            'entrada': analisados(drive), 'concluidas': feitas}, ensure_ascii=False, indent=1))
        for raiz, _, nomes in os.walk(dir_):
            for n in nomes:
                p = os.path.join(raiz, n)
                if not n.lower().endswith(IMAGENS) and not os.path.islink(p) and os.path.getsize(p) <= MAIOR:
                    z.write(p, 'processo/' + os.path.relpath(p, dir_))
    return b.getvalue()


# ---------- limite ----------
def achar_reset(x):
    if isinstance(x, dict):
        if isinstance(x.get('resetsAt'), (int, float)) and x.get('status', 'rejected') == 'rejected':
            return x
        for v in x.values():
            r = achar_reset(v)
            if r:
                return r
    return None


MESES = 'jan feb mar apr may jun jul aug sep oct nov dec'.split()
DIAS = 'mon tue wed thu fri sat sun'.split()


def hora_do_texto(texto, agora):
    """"resets 1:40am (UTC)", "resets Mon 12:00am", "resets Dec 31, 3am (UTC)" → datetime em UTC (a máquina da nuvem usa UTC)."""
    m = re.search(r'resets\s+(?:at\s+)?(?:([a-z]{3})[a-z]*\s*(\d{1,2})?,?\s+(?:at\s+)?)?(\d{1,2})(?::(\d{2}))?\s*([ap])m', texto, re.I)
    if not m:
        return None
    nome, dia, h, mi, ap = m.groups()
    t = agora.replace(hour=int(h) % 12 + (12 if ap.lower() == 'p' else 0), minute=int(mi or 0), second=0, microsecond=0)
    nome = (nome or '').lower()
    if nome in MESES and dia:
        t = t.replace(month=MESES.index(nome) + 1, day=int(dia))
        return t if t > agora - dt.timedelta(days=2) else t.replace(year=t.year + 1)
    if nome in DIAS:
        t += dt.timedelta(days=(DIAS.index(nome) - t.weekday()) % 7)
        return t if t > agora else t + dt.timedelta(days=7)
    return t if t > agora else t + dt.timedelta(days=1)


def ler_limite(hook, agora):
    texto = ' '.join(str(hook.get(k) or '') for k in ('last_assistant_message', 'error_details'))
    volta = info = None
    for x in linhas(hook.get('transcript_path')):
        info = achar_reset(x) or info
    if info:
        t = dt.datetime.fromtimestamp(info['resetsAt'], dt.timezone.utc)
        volta = t if t > agora else None
    volta = volta or hora_do_texto(texto, agora)
    semanal = 'week' in texto.lower() or str((info or {}).get('rateLimitType', '')).startswith('seven_day')
    return {'volta_em': volta.strftime('%Y-%m-%dT%H:%M:%SZ') if volta else '', 'tipo': 'semanal' if semanal else 'sessao'}


def parou():
    hook = json.load(sys.stdin)
    if os.environ.get('CLAUDE_CODE_REMOTE') != 'true':
        return
    d = ler_disparo(hook.get('transcript_path'))
    if not d:
        return
    drive, agora = Drive(d), dt.datetime.now(dt.timezone.utc)
    arqs = {f['name']: f['id'] for f in drive.listar(d['pasta_id'])}
    auto = {}
    if 'analise_auto.json' in arqs:
        auto = json.loads(drive.baixar(arqs['analise_auto.json']))
        if auto.get('estado') == 'pronta':     # parou depois de entregar: nada a retomar
            return
    dir_ = trabalho()
    feitas = concluidas(dir_) if dir_ else []
    # retomada que parou antes de trazer o andamento de volta: o que está no Drive continua valendo
    antigas = (auto.get('feitas') or []) if auto.get('retomar') and ANDAMENTO in arqs else []
    auto.update(formato='analise-auto/1', protocolo=d['protocolo'], analise_n=d.get('analise_n'),
                parou_em=agora.strftime('%Y-%m-%dT%H:%M:%SZ'), feitas=antigas)
    if hook.get('error') == 'rate_limit':
        auto.update(estado='limite', limite=ler_limite(hook, agora))
    else:
        auto.pop('limite', None)
        auto.update(estado='erro', motivo='o Claude parou no meio da análise: ' + str(hook.get('last_assistant_message') or hook.get('error') or 'erro')[:200])

    def gravar_estado():
        drive.gravar('analise_auto.json', json.dumps(auto, ensure_ascii=False, indent=2).encode(), 'application/json',
                     arqs.get('analise_auto.json'), {'estado': auto['estado']})
        if 'analise_auto.json' not in arqs:
            arqs.update((f['name'], f['id']) for f in drive.listar(d['pasta_id']))

    gravar_estado()                            # primeiro o aviso; o andamento pode demorar ou falhar
    if feitas:
        drive.gravar(ANDAMENTO, empacotar(dir_, drive, feitas), 'application/zip', arqs.get(ANDAMENTO))
        auto['feitas'] = feitas
        gravar_estado()


def restaurar():
    zero = 'Faça a análise completa, desde o começo.'
    d = ler_disparo()
    if not d:
        return print('Sem /tmp/disparo.json: nada a restaurar.', zero)
    drive = Drive(d)
    arqs = {f['name']: f['id'] for f in drive.listar(d['pasta_id'])}
    if ANDAMENTO not in arqs:
        return print('Não há andamento guardado.', zero)
    with zipfile.ZipFile(io.BytesIO(drive.baixar(arqs[ANDAMENTO]))) as z:
        info = json.loads(z.read('andamento.json'))
        if (info.get('protocolo'), info.get('analise_n')) != (d['protocolo'], d.get('analise_n')):
            return print('O andamento guardado é de outra análise.', zero)
        agora, antes = entrada(drive), info.get('entrada') or {}
        refazer = {'retorno-analise-pscip'} if agora.pop(COMPARACAO, None) != antes.pop(COMPARACAO, None) else set()
        if agora != antes:
            return print('Os documentos da pasta "entrada" mudaram desde a parada.', zero)
        dir_ = trabalho() or '/home/claude/processo'
        base = os.path.realpath(dir_)
        for n in z.namelist():
            alvo = os.path.realpath(os.path.join(base, n[len('processo/'):]))
            if n.startswith('processo/') and alvo.startswith(base + os.sep):
                os.makedirs(os.path.dirname(alvo), exist_ok=True)
                with open(alvo, 'wb') as f:
                    f.write(z.read(n))
    print(f'Andamento restaurado em {dir_}.')
    print('Skills CONCLUÍDAS (não rode de novo; use saidas/ e pend_*.json delas):', ', '.join(s for s in info['concluidas'] if s not in refazer) or 'nenhuma')
    print('Todas as outras exigidas, inclusive as que têm "inicio" sem "fim" no log_execucao.jsonl, rodam do começo.')


if __name__ == '__main__':
    acao = sys.argv[1] if len(sys.argv) > 1 else ''
    try:
        {'parou': parou, 'restaurar': restaurar}[acao]()
    except Exception as e:                     # nunca atrapalha a sessão; sem dados sensíveis na mensagem
        print(f'limite.py {acao}: {type(e).__name__}: {e}' if acao == 'restaurar' else f'limite.py: {type(e).__name__}', file=sys.stderr if acao == 'parou' else sys.stdout)
        if acao == 'restaurar':
            print('Não deu para restaurar. Faça a análise completa, desde o começo.')
