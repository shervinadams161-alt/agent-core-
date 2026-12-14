"""A fixed demonstration tool subprocess. Never dispatch code from its input."""
import json
import sys
import time


def main():
    request = json.load(sys.stdin)
    if request.get('delay', 0): time.sleep(request['delay'])
    if request.get('fail', False): sys.exit(3)
    if request.get('mode') == 'duplicate':
        print('{"value":1,"value":2}'); return
    if request.get('mode') == 'large':
        print(json.dumps({'value': 'x' * 10000})); return
    print(json.dumps({'value': request['a'] + request['b']}))


if __name__ == '__main__': main()
