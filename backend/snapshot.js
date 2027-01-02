const { execFile } = require('child_process');
const { createHash, randomBytes } = require('crypto');

const REALM = 'zerog-stream-to-nvr';
const NONCE = randomBytes(16).toString('hex');

const md5 = text => createHash('md5').update(text).digest('hex');

const isSignedIn = ({ method, url, headers }) => {
    const fields = (headers.authorization || '').matchAll(/(\w+)="?([^",]+)/g);
    const { nc, cnonce, response } = Object.fromEntries(Array.from(fields, ([, name, value]) => [name, value]));
    const login = md5(`comma:${REALM}:${process.env.STREAM_PASSWORD}`);
    return response === md5(`${login}:${NONCE}:${nc}:${cnonce}:auth:${md5(`${method}:${url}`)}`);
};

module.exports = server => {
    const { name, target, highQuality } = server.config;
    const stream = `rtsp://comma:${process.env.STREAM_PASSWORD}@${target.hostname}:${target.ports.rtsp}${highQuality.rtsp}`;
    const grabFrame = [
        '-nostdin', '-v', 'error', '-rtsp_transport', 'tcp', '-fpsprobesize', '0', '-i', stream,
        '-vf', 'select=key', '-frames:v', '1', '-q:v', '4', '-f', 'mjpeg', '-'
    ];

    server.listen = (request, response) => {
        if (request.url !== '/snapshot.png')
            return response.writeHead(404).end();
        if (!isSignedIn(request))
            return response.writeHead(401, { 'WWW-Authenticate': `Digest realm="${REALM}", nonce="${NONCE}", qop="auth"` }).end();

        execFile('ffmpeg', grabFrame, { encoding: 'buffer', maxBuffer: 4 * 1024 * 1024, timeout: 10000 }, (error, image) => {
            if (error || !image.length) {
                console.error(`zerog-stream-to-nvr: ${name} snapshot failed`);
                return response.writeHead(503).end();
            }
            response.writeHead(200, { 'Content-Type': 'image/jpeg', 'Content-Length': image.length }).end(image);
        });
    };
};
