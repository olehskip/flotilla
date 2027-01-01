import { once } from 'node:events';
import { createServer } from 'node:http';

/** Route the page's live requests to a private event stream until it closes. */
export async function liveStream(page) {
  let stream;
  const server = createServer((_request, response) => {
    response.writeHead(200, {
      'Content-Type': 'text/event-stream',
      'Cache-Control': 'no-cache',
    });
    response.write(': connected\n\n');
    stream = response;
  });
  page.once('close', () => {
    server.close();
    server.closeAllConnections();
  });
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  const url = `http://127.0.0.1:${server.address().port}/api/sessions/w1/live`;
  await page.route('**/api/sessions/w1/live', (route) => route.continue({ url }));
  return (event) => stream.write(`data: ${JSON.stringify(event)}\n\n`);
}
