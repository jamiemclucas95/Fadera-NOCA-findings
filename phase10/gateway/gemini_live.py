"""Private Gemini Live speech adapter for authenticated NOCA sockets.

https://aistudio.google.com/docs/live-api/live-transcribe
https://aistudio.google.com/api-reference/live/bidi-generate-content

Only a client-delimited, server-complete input transcription may leave
this module. Never pass assistant output or speculative text to an executor.
"""
import asyncio
import base64
import json
import logging
import re

URI=('wss://generativelanguage.googleapis.com/ws/'
     'google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent')
DEFAULT_MODEL='gemini-transcribe-live-1'
MODELS=(DEFAULT_MODEL,'gemini-live-1')
SESSION_SECONDS=600
IDLE_SECONDS=90
RECORD_SECONDS=25
FINAL_SECONDS=15

class _Closed(Exception):
    pass

class _Failure(Exception):
    def __init__(self,code):
        self.code=code

def _connect(uri,**options):
    # Only the deployment branch needs the WebSocket client dependency.
    from websockets.asyncio.client import connect
    class Direct(connect):
        # Never forward the credential in a redirected handshake.
        def process_redirect(self,exc):
            return exc
    # Even a verbose application logger must not see handshake headers or PCM.
    logger=logging.Logger('private.live',level=logging.CRITICAL+1)
    logger.propagate=False
    return Direct(uri,logger=logger,**options)

def _json(raw,code):
    def unique(entries):
        if len(dict(entries))!=len(entries):raise ValueError()
        return dict(entries)
    def invalid(_):raise ValueError()
    try:
        value=json.loads(raw,object_pairs_hook=unique,parse_constant=invalid)
        if type(value)!=dict:raise ValueError()
        return value
    except (ValueError,TypeError,RecursionError):
        raise _Failure(code) from None

def _setup(model):
    # VERBATIM inputTranscription is the authoritative transcription. SMART
    # mode edits text across turns and is unsuitable for command admission.
    speech=model==DEFAULT_MODEL
    config={'customVocabulary':['Dave','Ableton Live','FL Studio','MIDI','BPM',
        'plugins','VST3','Serum','FabFilter','Piano Roll','Arrangement View',
        'Session View','Channel Rack','Playlist','sidechain','automation']}
    if speech:config['mode']='VERBATIM'
    return dict(setup=dict(model='models/'+model,
        generationConfig=dict(responseModalities=['TEXT' if speech else 'AUDIO']),
        inputAudioTranscription=config,
        realtimeInputConfig=dict(automaticActivityDetection=dict(disabled=True))))

async def _client(ws):
    event=await ws.receive()
    if event['type']=='websocket.disconnect':raise _Closed()
    if event['type']!='websocket.receive':raise _Failure('protocol')
    b=event.get('bytes')
    if b is not None:
        if type(b)!=bytes or not 320<=len(b)<=32000 or len(b)%2 or event.get('text') is not None:
            raise _Failure('audio')
        return b
    raw=event.get('text')
    if type(raw)!=str or len(raw)>160:raise _Failure('protocol')
    obj=_json(raw,'protocol')
    if obj=={'type':'close'}:raise _Closed()
    if (set(obj)!={'type','id'} or obj['type'] not in ('start','end','cancel')
            or type(obj['id'])!=int or not 1<=obj['id']<=2147483647):
        raise _Failure('protocol')
    return obj

def _drain(inbox):
    while True:
        try:inbox.get_nowait()
        except asyncio.QueueEmpty:break

async def _collect(ws,turn,inbox):
    """Keep accepting cancel and close while TLS, setup or finalization blocks."""
    total=0
    async with asyncio.timeout(RECORD_SECONDS):
        while True:
            event=await _client(ws)
            if type(event)==bytes:
                total+=len(event)
                if total>640000:raise _Failure('audio')
                inbox.put_nowait(event)
            elif event=={'type':'cancel','id':turn}:
                _drain(inbox)
                return None
            elif event=={'type':'end','id':turn}:
                if total<6400:raise _Failure('audio')
                inbox.put_nowait(None)
                break
            else:raise _Failure('protocol')
    async with asyncio.timeout(FINAL_SECONDS):
        if await _client(ws)!={'type':'cancel','id':turn}:raise _Failure('protocol')
    _drain(inbox)
    return None

async def _upload(google,inbox,ended):
    await google.send('{"realtimeInput":{"activityStart":{}}}')
    while (frame:=await inbox.get()) is not None:
        audio=dict(data=base64.b64encode(frame).decode('ascii'),mimeType='audio/pcm;rate=16000')
        await google.send(json.dumps(dict(realtimeInput=dict(audio=audio)),separators=(',',':')))
    await google.send('{"realtimeInput":{"activityEnd":{}}}')
    ended.set()

async def _read(google,ended,transcribe=False):
    parts=[]
    length=0
    complete=confirmed=processing=False
    started=generated=activity_end=needs_input=False
    partial=''
    while True:
        event=_json(await google.recv(),'provider')
        if 'goAway' in event:raise _Failure('go_away')
        if any(k in event for k in ('error','setupComplete','toolCall','toolCallCancellation')):
            raise _Failure('provider')
        content=event.get('serverContent',{})
        if type(content)!=dict:raise _Failure('provider')
        interrupted=content.get('interrupted',False)
        if type(interrupted)!=bool:raise _Failure('provider')
        if interrupted:return None
        # A completed generation can still be part of an unfinished
        # interaction. Never dispatch a rejected or incomplete segment.
        reason=content.get('turnCompleteReason','TURN_COMPLETE_REASON_UNSPECIFIED')
        if reason not in ('TURN_COMPLETE_REASON_UNSPECIFIED','NEED_MORE_INPUT'):
            raise _Failure('provider')
        status=content.get('interactionStatus','INTERACTION_STATUS_UNSPECIFIED')
        if status=='IN_PROGRESS':
            processing=True
            complete=False
        elif status=='IDLE':processing=False
        elif status!='INTERACTION_STATUS_UNSPECIFIED':raise _Failure('provider')
        # Never ingest modelTurn, outputTranscription, interimInputTranscription
        # or tool arguments. Input events may arrive out of order relative to
        # turnComplete, and an older model may explicitly mark a partial.
        if 'inputTranscription' in content:
            item=content['inputTranscription']
            if type(item)!=dict or type(item.get('finished',True))!=bool:raise _Failure('provider')
            text=item.get('text','')
            if (type(text)!=str or len(text)>800 or
                    any(not c.isprintable() and not c.isspace() for c in text)):
                raise _Failure('provider')
            # An explicit partial followed by a suffix-only final must not
            # drop the earlier context (especially a preceding negation).
            if partial and not text.startswith(partial):raise _Failure('provider')
            confirmed=item.get('finished',True)
            partial='' if confirmed else text
            if confirmed:
                length+=len(text)
                if length>800 or len(parts)>=256:raise _Failure('provider')
                parts.append(text)
        # Live Transcribe 1 in VERBATIM mode can finish without turnComplete.
        # With manual VAD, the observed sequence is ACTIVITY_START, final
        # inputTranscription, generationComplete, ACTIVITY_END. Require the
        # entire boundary and a client end before accepting this alternative.
        needs_input |= bool(content.get('waitingForInput')) or reason=='NEED_MORE_INPUT'
        if transcribe:
            activity=event.get('voiceActivity',{})
            if type(activity)!=dict:raise _Failure('provider')
            if activity.get('type')=='ACTIVITY_START':
                if started or activity_end:raise _Failure('provider')
                started=True
            if content.get('generationComplete') is True and ended.is_set() and started:
                generated=True
            if activity.get('type')=='ACTIVITY_END' and started:
                if not ended.is_set():raise _Failure('provider')
                activity_end=True
            if generated and activity_end and not processing:
                if needs_input:return ''
                complete=True
        if content.get('turnComplete') is True:
            if not ended.is_set():raise _Failure('provider')
            # One upstream connection holds exactly one client phrase.
            # Ask for a repeat without shutting down the microphone.
            if needs_input:return ''
            complete=not processing
        if complete and confirmed:return ' '.join(''.join(parts).split())

async def _race(first,second,*,upload=False):
    a=asyncio.create_task(first)
    b=asyncio.create_task(second)
    try:
        done,_=await asyncio.wait((a,b),return_when=asyncio.FIRST_COMPLETED)
        if a in done:
            value=await a
            if not upload:return value
        return await b
    finally:
        for task in (a,b):
            if not task.done():task.cancel()
        await asyncio.gather(a,b,return_exceptions=True)

async def _provider(inbox,key,model,connect):
    # Upstream events carry no client turn ID and Google does not guarantee
    # that input transcription precedes turnComplete. A fresh upstream stream
    # prevents delayed audio from ever becoming the next command.
    async with connect(URI,additional_headers={'x-goog-api-key':key},proxy=None,
                       compression=None,max_size=262144,max_queue=8,open_timeout=7,close_timeout=2) as google:
        async with asyncio.timeout(7):
            await google.send(json.dumps(_setup(model),separators=(',',':')))
            response=_json(await google.recv(),'provider')
            if type(response.get('setupComplete'))!=dict or set(response)-{'setupComplete','usageMetadata'}:
                raise _Failure('provider')
        ended=asyncio.Event()
        return await _race(_upload(google,inbox,ended),_read(google,ended,model==DEFAULT_MODEL),upload=True)

async def _turn(ws,turn,key,model,connect,authorize,finish_turn):
    if authorize is not None:
        try:
            if await authorize() is False:raise _Failure('access')
        except Exception as exc:
            raise _Failure('busy' if getattr(exc,'status_code',None)==429 else 'access') from None
    # At most 20 s of PCM plus one end marker even if provider setup stalls.
    inbox=asyncio.Queue(maxsize=2001)
    try:
        return await _race(_collect(ws,turn,inbox),_provider(inbox,key,model,connect))
    finally:
        _drain(inbox)
        if finish_turn is not None:await finish_turn()

async def serve(ws,key,model=DEFAULT_MODEL,*,connect=None,authorize=None,finish_turn=None):
    """The gateway authenticates the seat before entry. Never log traffic or exceptions."""
    error=None
    try:
        await ws.accept()
        async with asyncio.timeout(SESSION_SECONDS):
            if model not in MODELS or not isinstance(key,str) or not re.fullmatch(r'[!-~]{1,8192}',key):
                raise _Failure('configuration')
            await ws.send_json({'type':'ready','protocol':1})
            last=0
            while True:
                async with asyncio.timeout(IDLE_SECONDS):
                    start=await _client(ws)
                if type(start)!=dict or start['type']!='start' or start['id']<=last:raise _Failure('protocol')
                last=start['id']
                text=await _turn(ws,last,key,model,connect or _connect,authorize,finish_turn)
                if text is None:await ws.send_json(dict(type='cancelled',id=last))
                else:await ws.send_json(dict(type='final',id=last,text=text))
    except _Closed:pass
    except _Failure as exc:error=exc.code
    except TimeoutError:error='timeout'
    except Exception:error='provider'
    finally:
        try:
            async with asyncio.timeout(2):
                if error:await ws.send_json(dict(type='error',code=error))
                code=1000 if not error else 1008 if error in ('audio','protocol','access','busy') else 1011
                await ws.close(code=code)
        except Exception:pass  # The client may already have closed its side.
