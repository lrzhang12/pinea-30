#!/usr/bin/env python3
# 松果CAM 拍照服务：给「30 秒跨境上架工作台」提供 JPEG 帧
#
#   GET /health            健康检查
#   GET /shot?q=85         取一帧 JPEG（浏览器轮询即当取景器用）
#   GET /close             立即释放摄像头
#
# 两条硬约束：
#   1) MaixPy 初始化摄像头要装信号处理器，只能在主线程做。
#      所以 HTTP 线程不碰相机，只把请求塞进队列，主线程统一执行。
#   2) 遵守松果CAM 约定：空闲 20 秒自动 close()；开相机期间把 PID 写进
#      /maixapp/modelbest/run/busy，释放时删掉；不写 /maixapp/modelbest/ 下其他东西。

import os
import sys
import json
import time
import queue
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

PORT = 8000
BUSY_FILE = '/maixapp/modelbest/run/busy'
IDLE_SEC = 20
WAIT_SEC = 25
# 实测：驱动在 RGB888 下高度超过 960 会报 "must not exceed 1920x1080"，
# 1280x960 / 1280x720 可用（传感器原生 2560x1440）。优先 4:3，利于主图和 9:16 裁切。
RES_CANDIDATES = [(1280, 960), (1280, 720), (1024, 768), (640, 480)]

_jobs = queue.Queue()
_cam = None
_last_use = 0.0


def log(*a):
    print('[pinea-cam]', *a, flush=True)


def set_busy(on):
    try:
        if on:
            os.makedirs(os.path.dirname(BUSY_FILE), exist_ok=True)
            with open(BUSY_FILE, 'w') as f:
                f.write(str(os.getpid()))
        elif os.path.exists(BUSY_FILE):
            os.remove(BUSY_FILE)
    except Exception as e:
        log('busy file error:', e)


def open_cam():
    global _cam
    from maix import camera
    if _cam is not None and _cam.is_opened():
        return _cam
    last = None
    for w, h in RES_CANDIDATES:
        try:
            cam = camera.Camera(w, h)
            try:
                cam.skip_frames(6)
            except Exception:
                pass
            _cam = cam
            set_busy(True)
            log('camera opened at %dx%d' % (w, h))
            return _cam
        except Exception as e:
            last = e
            log('open %dx%d failed: %s' % (w, h, e))
    raise RuntimeError('camera open failed: %s' % last)


def close_cam(reason='idle'):
    global _cam
    if _cam is not None:
        try:
            _cam.close()
        except Exception as e:
            log('close error:', e)
        _cam = None
        log('camera closed (%s)' % reason)
    set_busy(False)


def worker_loop():
    """主线程：串行处理取帧请求，并在空闲时释放摄像头。"""
    global _last_use
    from maix import camera  # noqa: F401  导入预热，避免首次请求卡在导入
    log('camera module ready')
    while True:
        try:
            ev, out, quality = _jobs.get(timeout=0.5)
        except queue.Empty:
            if _cam is not None and time.time() - _last_use > IDLE_SEC:
                close_cam()
            continue
        try:
            if out.get('close'):
                close_cam('request')
            else:
                cam = open_cam()
                _last_use = time.time()
                img = cam.read()
                _last_use = time.time()
                out['data'] = img.to_jpeg(quality).to_bytes()
        except Exception as e:
            out['error'] = e
        finally:
            ev.set()


def request_frame(quality):
    ev = threading.Event()
    out = {}
    _jobs.put((ev, out, quality))
    if not ev.wait(timeout=WAIT_SEC):
        raise RuntimeError('camera timeout')
    if 'error' in out:
        raise out['error']
    return out['data']


def board_info():
    info = {'ok': True, 'port': PORT, 'idleSec': IDLE_SEC}
    try:
        info['host'] = os.uname().nodename
    except Exception:
        pass
    try:
        with open('/boot/ver') as f:
            info['ver'] = f.read().strip()
    except Exception:
        pass
    try:
        with open('/proc/meminfo') as f:
            for line in f:
                if line.startswith('MemAvailable'):
                    info['memAvailableMB'] = int(line.split()[1]) // 1024
                    break
    except Exception:
        pass
    info['camera'] = 'open' if (_cam is not None and _cam.is_opened()) else 'idle'
    info['ldLibraryPath'] = os.environ.get('LD_LIBRARY_PATH', '')
    return info


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    server_version = 'PineaCam/1.0'

    def _cors(self):
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Methods', 'GET, OPTIONS')
        self.send_header('Access-Control-Allow-Headers', '*')
        self.send_header('Cache-Control', 'no-store')

    def _send(self, code, ctype, body):
        if isinstance(body, str):
            body = body.encode('utf-8')
        self.send_response(code)
        self._cors()
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.send_header('Content-Length', '0')
        self.end_headers()

    def do_GET(self):
        u = urlparse(self.path)
        qs = parse_qs(u.query)

        if u.path == '/health':
            self._send(200, 'application/json', json.dumps(board_info(), ensure_ascii=False))

        elif u.path == '/shot':
            try:
                q = int(qs.get('q', ['85'])[0])
            except Exception:
                q = 85
            q = max(40, min(95, q))
            try:
                data = request_frame(q)
                self._send(200, 'image/jpeg', data)
            except Exception as e:
                msg = str(e)
                log('shot failed:', msg)
                if 'cannot open shared object' in msg or 'ImportError' in msg:
                    hint = '板端环境缺共享库，检查服务的 LD_LIBRARY_PATH'
                elif 'signal only works' in msg:
                    hint = '相机必须在主线程初始化，检查是否有别的线程抢先初始化了'
                elif 'pool' in msg.lower() or 'busy' in msg.lower() or 'camera open' in msg.lower():
                    hint = '摄像头可能被首页应用或 O5 Harness 占用，先在板上按 Func 回到首页'
                else:
                    hint = '看板端日志 /var/log/pinea-cam.log'
                self._send(503, 'application/json',
                           json.dumps({'ok': False, 'error': msg, 'hint': hint}, ensure_ascii=False))

        elif u.path == '/close':
            ev = threading.Event()
            out = {'close': True}
            _jobs.put((ev, out, 0))
            ev.wait(timeout=WAIT_SEC)
            self._send(200, 'application/json', '{"ok":true}')

        else:
            self._send(404, 'application/json', '{"ok":false,"error":"not found"}')

    def log_message(self, fmt, *args):
        if self.path and '/shot' in self.path:
            return
        log(self.client_address[0], fmt % args)


def selftest():
    log('selftest: grabbing one frame')
    t0 = time.time()
    try:
        cam = open_cam()
        img = cam.read()
        data = img.to_jpeg(90).to_bytes()
        with open('/tmp/pinea_selftest.jpg', 'wb') as f:
            f.write(data)
        log('ok %d bytes in %.2fs -> /tmp/pinea_selftest.jpg'
            % (len(data), time.time() - t0))
    except Exception as e:
        log('FAIL:', e)
        return 1
    finally:
        close_cam('selftest')
    return 0


def main():
    if '--selftest' in sys.argv:
        sys.exit(selftest())

    srv = ThreadingHTTPServer(('0.0.0.0', PORT), Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    log('listening on 0.0.0.0:%d' % PORT)

    try:
        worker_loop()          # 主线程常驻，独占相机
    except KeyboardInterrupt:
        pass
    finally:
        close_cam('shutdown')
        srv.shutdown()


if __name__ == '__main__':
    main()
