"""Bound upload bodies before multipart parsing; keep ordinary routes untouched."""
import tempfile

from starlette.responses import JSONResponse


class UploadBodyLimit:
    def __init__(self, app, max_file_bytes, paths):
        self.app = app
        self.limit = max_file_bytes + 65536
        self.paths = paths

    async def __call__(self, scope, receive, send):
        if (scope['type'] != 'http' or scope['method'] != 'POST'
                or not any(scope['path'] == path or
                           (path.endswith('/') and scope['path'].startswith(path))
                           for path in self.paths)):
            return await self.app(scope, receive, send)

        async def reject(status=413, detail='Upload body too large'):
            await JSONResponse({'detail': detail}, status_code=status)(scope, receive, send)

        for name, value in scope.get('headers', []):
            if name.lower() == b'content-length':
                try:
                    length = int(value)
                    if length < 0:
                        raise ValueError
                except ValueError:
                    return await reject(400, 'Invalid Content-Length')
                if length > self.limit:
                    return await reject()

        # Spool before invoking the parser so no partial multipart resources or
        # parser exception can mask a 413. At most 64 KiB stays in this buffer's RAM.
        with tempfile.SpooledTemporaryFile(max_size=65536) as body:
            size = 0
            while True:
                message = await receive()
                if message['type'] == 'http.disconnect':
                    return
                chunk = message.get('body', b'')
                size += len(chunk)
                if size > self.limit:
                    return await reject()
                if size > 65536:
                    body.rollover()
                body.write(chunk)
                if not message.get('more_body', False):
                    break
            body.seek(0)
            complete = False

            async def bounded_receive():
                nonlocal complete
                if complete:
                    return await receive()
                chunk = body.read(65536)
                complete = body.tell() == size
                return {'type': 'http.request', 'body': chunk, 'more_body': not complete}

            await self.app(scope, bounded_receive, send)
