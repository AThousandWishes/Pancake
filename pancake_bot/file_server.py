import argparse
import http.server
import socket
import socketserver
import os
from functools import partial

def get_local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"

def run(host: str, port: int, directory: str):
    directory = os.path.abspath(directory)
    os.makedirs(directory, exist_ok=True)
    handler_class = partial(http.server.SimpleHTTPRequestHandler, directory=directory)

    with socketserver.ThreadingTCPServer((host, port), handler_class) as httpd:
        httpd.allow_reuse_address = True
        local_ip = get_local_ip()
        print(f"Serving directory: {directory}")
        print(f"Accessible URLs (examples):")
        print(f"  http://{local_ip}:{port}/    (from other hosts on LAN)")
        print(f"  http://127.0.0.1:{port}/     (from local machine)")
        print("To expose to Minecraft server on the same machine, use one of the above URLs.")
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("Shutting down server...")
            httpd.server_close()

if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--host", default="127.0.0.1", help="Host to bind to (default 127.0.0.1)")
    p.add_argument("--port", default=8080, type=int, help="Port to bind to (default 8080)")
    p.add_argument("--dir", default="skins", help="Directory to serve (default skins)")
    args = p.parse_args()
    run(args.host, args.port, args.dir)
