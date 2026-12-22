"""Simulated caller: speaks real audio to the bot over the public address."""
import asyncio, audioop, base64, json, os, sys, time, uuid, boto3, websockets
HOST = os.environ["PUBLIC_HOST"]; LIMIT = float(os.getenv("LIMIT", "55"))
polly = boto3.client("polly")
def say(t, voice="Matthew"):
    pcm = polly.synthesize_speech(Text=t, VoiceId=os.getenv("VOICE", voice), Engine="neural", OutputFormat="pcm", SampleRate="8000")["AudioStream"].read()
    return audioop.lin2ulaw(pcm, 2)
async def main(lines):
    clips = [say(l) for l in lines]; sid = "web-test-" + uuid.uuid4().hex[:8]; t0 = time.time(); st = {"last": 0, "bytes": 0, "voiced": 0}
    async with websockets.connect(f"wss://{HOST}/ws", additional_headers={"Origin": f"https://{HOST}"}) as ws:
        await ws.send(json.dumps({"event": "connected", "protocol": "Call", "version": "1.0.0"}))
        await ws.send(json.dumps({"event": "start", "streamSid": sid, "start": {"streamSid": sid, "callSid": sid, "accountSid": "web", "customParameters": {"language": os.getenv("CALL_LANG", "")}}}))
        async def rx():
            async for m in ws:
                m = json.loads(m)
                if m.get("event") == "media":
                    d = base64.b64decode(m["media"]["payload"]); now = time.time()
                    if audioop.rms(audioop.ulaw2lin(d, 2), 2) > 150:
                        if not st["voiced"]: print(f"{now-t0:5.1f}s bot starts speaking"); st["voiced"] = 1
                        st["bytes"] += len(d); st["last"] = now
        r = asyncio.create_task(rx()); q = list(zip(lines, clips)); buf = b""; spoke_end = 0; nxt = time.time()
        while time.time() - t0 < LIMIT and not r.done():
            now = time.time()
            if not buf and q and st["voiced"] and now - st["last"] > 1.6:
                l, buf = q.pop(0); print(f"{now-t0:5.1f}s caller: {l}"); st["voiced"] = 0
            f, buf = (buf[:160].ljust(160, b"\xff"), buf[160:]) if buf else (b"\xff" * 160, b"")
            await ws.send(json.dumps({"event": "media", "streamSid": sid, "media": {"payload": base64.b64encode(f).decode()}}))
            if not q and not buf and st["voiced"] and now - st["last"] > 3: break
            nxt += 0.02; await asyncio.sleep(max(0, nxt - time.time()))
        await ws.send(json.dumps({"event": "stop", "streamSid": sid})); r.cancel()
    print(f"bot audio received: {st['bytes']/8000:.1f}s; unsent lines: {len(q)}; sid {sid}")
asyncio.run(main(sys.argv[1:]))
