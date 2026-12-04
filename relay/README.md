# Primus Presenter Remote Relay

Minimal WebSocket relay for hosting the remote UI on Vercel/static hosting while the desktop app stays the source of truth.

## Deploy
Deploy this folder to any WebSocket-capable host (Render, Railway, Fly, VPS, etc.). Set `PORT` if required.

## Protocol
- Host (desktop): `wss://RELAY/ws?role=host&session=SESSION&token=TOKEN`
- Client (Vercel UI): `wss://RELAY/ws?role=client&session=SESSION&token=TOKEN`

Clients send command messages to host. Host broadcasts state messages to clients. Relay is dumb forwarding by session.
