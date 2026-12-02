import json
import os
from pathlib import Path
import subprocess
import threading
import uuid
from urllib.parse import parse_qs, urlencode, urlparse
from setup_tools import TOOLS, install

HIDDEN = getattr(subprocess, 'CREATE_NO_WINDOW', 0)

def normalize_url(value, playlist=False):
    url = urlparse(value.strip())
    if url.scheme not in ('http', 'https') or url.hostname not in (
        'youtube.com', 'www.youtube.com', 'm.youtube.com', 'music.youtube.com', 'youtu.be', 'www.youtu.be'
    ) or url.username or url.password:
        raise ValueError('올바른 유튜브 주소를 입력해주세요.')
    query = parse_qs(url.query)
    if playlist:
        identifier = query.get('list', [''])[0]
        if not identifier:
            raise ValueError('재생목록 주소에 list 정보가 없습니다. 한 곡 모드를 선택하거나 재생목록 주소를 입력해주세요.')
        return 'https://www.youtube.com/playlist?' + urlencode({'list': identifier})
    video = query.get('v', [''])[0]
    parts = url.path.strip('/').split('/')
    if url.hostname in ('youtu.be', 'www.youtu.be'):
        video = parts[0]
    elif len(parts) > 1 and parts[0] in ('shorts', 'live', 'embed'):
        video = parts[1]
    if not video:
        raise ValueError('한 곡 모드에서는 동영상 주소를 입력해주세요.')
    return 'https://www.youtube.com/watch?' + urlencode({'v': video})

def command(url, folder, playlist=False):
    folder = Path(folder).resolve()
    template = ('%(playlist_title).70s/%(playlist_index)03d - ' if playlist else '') + '%(title).100s [%(id)s].%(ext)s'
    return [str(TOOLS / 'yt-dlp.exe'), '--ignore-config', '--no-plugin-dirs',
            '--ffmpeg-location', str(TOOLS), '--js-runtimes', f'deno:{TOOLS / "deno.exe"}',
            '--yes-playlist' if playlist else '--no-playlist', '--no-abort-on-error',
            '--windows-filenames', '--no-overwrites', '--newline', '--no-colors', '--no-quiet', '--progress',
            '--encoding', 'utf-8', '--socket-timeout', '25', '--retries', '3',
            '-f', 'bestaudio/best', '-x', '--audio-format', 'mp3', '--audio-quality', '320K',
            '--embed-metadata', '--embed-thumbnail', '--convert-thumbnails', 'jpg',
            '--progress-template', 'download:PROGRESS:%(progress._percent_str)s',
            '--print', 'before_dl:ITEM:%(.{id,title,playlist_index})j',
            '--print', 'after_move:FILE:%(.{id,title,playlist_index,filepath})j', '--no-simulate',
            '-P', str(folder), '-P', 'temp:' + str(Path(folder) / '.goyo-partials' / uuid.uuid4().hex),
            '-o', template, '--', normalize_url(url, playlist)]

class Downloader:
    def __init__(self, emit):
        self.emit = emit
        self.cancelled = threading.Event()
        self.process = None
        self.lock = threading.Lock()

    def stop(self):
        self.cancelled.set()
        with self.lock:
            if self.process and self.process.poll() is None:
                subprocess.run(['taskkill', '/PID', str(self.process.pid), '/T', '/F'],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=HIDDEN)

    def launch(self, args):
        with self.lock:
            if self.cancelled.is_set():
                raise InterruptedError()
            self.process = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding='utf-8', errors='replace', creationflags=HIDDEN)
        return self.process

    def playlist_entries(self, url):
        self.emit('log', '재생목록의 영상 제목을 확인하는 중…')
        process = self.launch([str(TOOLS / 'yt-dlp.exe'), '--ignore-config', '--no-plugin-dirs',
            '--flat-playlist', '--dump-single-json', '--no-abort-on-error', '--no-colors',
            '--encoding', 'utf-8', '--socket-timeout', '25', '--retries', '3',
            '--', normalize_url(url, True)])
        data = None
        for line in process.stdout:
            if line.startswith('{'):
                data = json.loads(line)
            elif line.strip():
                self.emit('log', line.strip())
        code = process.wait()
        if self.cancelled.is_set():
            raise InterruptedError()
        if code or data is None:
            raise RuntimeError('재생목록을 확인하지 못했습니다. 위 오류 기록을 확인해주세요.')
        return {(entry.get('playlist_index') or index, entry.get('id')): entry
                for index, entry in enumerate(data.get('entries') or [], 1) if entry}

    def report(self, completed, entries, saved, stopped=False):
        missing = [entry for key, entry in entries.items() if key not in saved]
        lines = [f'저장 확인 : {completed}곡']
        if stopped:
            lines.append(f'중지로 저장 미확인 : {len(missing)}개 (미시작 영상 포함)')
        else:
            lines.append(f'저장 실패 : {len(missing)}개')
            if missing:
                lines.append('저장 실패한 영상 제목:')
                for entry in missing:
                    title = entry.get('title') or '제목 확인 불가'
                    identifier = entry.get('id')
                    lines.append(f'- {title}' + (f' [영상 ID: {identifier}]' if identifier else ''))
        self.emit('log', '\n'.join(lines))
        return len(missing)

    def run(self, url, folder, playlist=False, update=False):
        completed, errors = 0, 0
        entries, saved = {}, set()
        try:
            install(lambda s: self.emit('log', s), self.cancelled, update=update)
            if self.cancelled.is_set():
                raise InterruptedError()
            if update:
                self.emit('log', '도구 업데이트 완료. MP3를 받으려면 MP3 다운로드 버튼을 눌러주세요.')
                self.emit('done', '도구 업데이트 완료')
                return
            args = command(url, folder, playlist)
            if playlist:
                entries = self.playlist_entries(url)
            else:
                identifier = parse_qs(urlparse(normalize_url(url)).query)['v'][0]
                entries[(None, identifier)] = {'id': identifier}
            Path(folder).mkdir(parents=True, exist_ok=True)
            self.launch(args)
            for line in self.process.stdout:
                line = line.strip()
                if line.startswith('PROGRESS:'):
                    try:
                        self.emit('progress', float(line.split(':', 1)[1].strip().rstrip('%')))
                    except ValueError:
                        pass
                elif line.startswith(('ITEM:', 'FILE:')):
                    entry = json.loads(line[5:])
                    key = (entry.get('playlist_index'), entry.get('id'))
                    entries[key] = entry
                    if line.startswith('ITEM:'):
                        continue
                    path = entry.get('filepath') or ''
                    if Path(path).is_file() and Path(path).suffix.lower() == '.mp3':
                        saved.add(key)
                        completed = len(saved)
                        self.emit('log', f'저장 확인 · {path}')
                        self.emit('count', completed)
                else:
                    if line.startswith('ERROR:'):
                        errors += 1
                    if line:
                        self.emit('log', line)
            code = self.process.wait()
            failed = self.report(completed, entries, saved, self.cancelled.is_set())
            if self.cancelled.is_set():
                self.emit('done', f'중지됨 · 저장 확인 {completed}곡')
            elif failed or code or errors:
                self.emit('done', f'저장 확인 {completed}곡 · 저장 실패 : {failed}개 · 기록을 확인해주세요.')
            elif completed:
                self.emit('done', f'완료 · 저장 확인 {completed}곡')
            else:
                self.emit('done', '저장된 MP3가 없습니다. 아래 기록을 확인해주세요.')
        except InterruptedError:
            self.emit('done', f'중지됨 · 저장 확인 {completed}곡')
        except Exception as error:
            self.emit('log', str(error))
            self.emit('done', '작업 실패 · 아래 기록을 확인해주세요.')
        finally:
            self.emit('idle', None)
