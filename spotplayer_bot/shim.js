// Encoder shim for running the Windows decoder under Wine on Linux.
// The decoder (Windows Node) spawns this script instead of the Python
// encoder; we forward our stdin (the packet protocol) over a local TCP
// connection to the Linux Python encoder listening on the given port.
const net = require('net');
const port = parseInt(process.argv[2], 10);
if (!port) { console.error('shim: bad port'); process.exit(2); }
const sock = net.connect(port, '127.0.0.1', () => {
  process.stdin.pipe(sock);
});
sock.on('error', (e) => { console.error('shim tcp:', e.message); process.exit(1); });
process.stdin.on('end', () => { try { sock.end(); } catch (e) {} });
