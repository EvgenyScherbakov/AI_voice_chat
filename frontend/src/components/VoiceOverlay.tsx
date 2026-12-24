import React, { useCallback, useEffect, useRef, useState } from 'react'

type VoiceState = 'connecting' | 'listening' | 'thinking' | 'speaking' | 'error'

import type { SourceItem } from '../types'

interface Message {
  role: 'user' | 'assistant'
  content: string
}

interface Props {
  onClose: () => void
  initialMessages?: Message[]
  onTurnComplete?: (userText: string, assistantText: string, sources: SourceItem[]) => void
  onResetContext?: () => void
}

interface TranscriptEntry {
  id: number
  role: 'user' | 'assistant'
  text: string
  sources?: SourceItem[]
}

const TARGET_SAMPLE_RATE = 16000
const CHUNK_MS = 50
// Джиттер-буфер сглаживает поступление чанков TTS, не задерживая первый звук.
const JITTER_BUFFER_S = 0.08
const DEBUG = new URLSearchParams(window.location.search).get('debug') === '1'

function isSecure() {
  return window.isSecureContext || window.location.hostname === 'localhost' || window.location.hostname === '127.0.0.1'
}

function sourceHost(url: string): string {
  try {
    return new URL(url).hostname.replace(/^www\./, '')
  } catch {
    return url
  }
}

function floatTo16BitPCM(float32: Float32Array): Int16Array {
  const out = new Int16Array(float32.length)
  for (let i = 0; i < float32.length; i++) {
    const s = Math.max(-1, Math.min(1, float32[i]))
    out[i] = s < 0 ? s * 0x8000 : s * 0x7fff
  }
  return out
}

function int16ToBase64(int16: Int16Array): string {
  const bytes = new Uint8Array(int16.buffer)
  let binary = ''
  const chunk = 0x8000
  for (let i = 0; i < bytes.length; i += chunk) {
    const sub = bytes.subarray(i, i + chunk)
    binary += String.fromCharCode.apply(null, Array.from(sub) as unknown as number[])
  }
  return btoa(binary)
}

function base64ToInt16(b64: string): Int16Array {
  const binary = atob(b64)
  const bytes = new Uint8Array(binary.length)
  for (let i = 0; i < binary.length; i++) bytes[i] = binary.charCodeAt(i)
  return new Int16Array(bytes.buffer)
}

function resampleToTarget(input: Float32Array, inRate: number, outRate: number): Float32Array {
  if (inRate === outRate) return input
  const ratio = inRate / outRate
  const newLength = Math.round(input.length / ratio)
  const out = new Float32Array(newLength)
  for (let i = 0; i < newLength; i++) {
    const idx = i * ratio
    const idx0 = Math.floor(idx)
    const idx1 = Math.min(idx0 + 1, input.length - 1)
    const frac = idx - idx0
    out[i] = input[idx0] * (1 - frac) + input[idx1] * frac
  }
  return out
}

function formatTiming(ms: Record<string, number>): string {
  const v = (k: string) => (typeof ms[k] === 'number' ? `${ms[k]} мс` : '—')
  return [
    `до поиска ${v('t1')}`,
    `первое предложение ${v('t2')}`,
    `первый звук ${v('t3')}`,
    `воспроизведение ${v('t4')}`,
  ].join(' · ')
}

export function VoiceOverlay({ onClose, initialMessages = [], onTurnComplete, onResetContext }: Props) {
  const [state, setState] = useState<VoiceState>('connecting')
  const [statusText, setStatusText] = useState('Подключение…')
  // История голосового диалога живёт только здесь и не попадает в текстовый чат.
  const [entries, setEntries] = useState<TranscriptEntry[]>([])
  const [muted, setMuted] = useState(false)
  const [errorText, setErrorText] = useState<string | null>(null)
  const [timing, setTiming] = useState<Record<string, number> | null>(null)
  const [secure] = useState(isSecure())
  const targetRateRef = useRef(TARGET_SAMPLE_RATE)

  const wsRef = useRef<WebSocket | null>(null)
  const streamRef = useRef<MediaStream | null>(null)
  const audioCtxRef = useRef<AudioContext | null>(null)
  const playCtxRef = useRef<AudioContext | null>(null)
  const workletRef = useRef<AudioWorkletNode | null>(null)
  const sourceRef = useRef<MediaStreamAudioSourceNode | null>(null)
  const playQueueTimeRef = useRef<number>(0)
  const playingSourcesRef = useRef<Set<AudioBufferSourceNode>>(new Set())
  const fillerSourcesRef = useRef<Set<AudioBufferSourceNode>>(new Set())
  const fillerPlayingRef = useRef(false)
  const playbackStartedSentRef = useRef(false)
  const mountedRef = useRef(true)
  const entryIdRef = useRef(0)
  const newAssistantTurnRef = useRef(true)
  const turnUserRef = useRef('')
  const turnAssistantRef = useRef('')
  const turnSourcesRef = useRef<SourceItem[]>([])
  const transcriptRef = useRef<HTMLDivElement | null>(null)
  const closedRef = useRef(false)
  const [textInput, setTextInput] = useState('')

  const resetTranscript = () => {
    entryIdRef.current = 0
    newAssistantTurnRef.current = true
    setEntries([])
    setTiming(null)
  }

  const setVoiceState = (s: VoiceState, text: string) => {
    setState(s)
    setStatusText(text)
  }

  const cleanupAudio = useCallback(() => {
    // stop mic tracks
    if (streamRef.current) {
      for (const t of streamRef.current.getTracks()) t.stop()
      streamRef.current = null
    }
    // disconnect worklet/source
    try { sourceRef.current?.disconnect() } catch {}
    try { workletRef.current?.disconnect() } catch {}
    sourceRef.current = null
    workletRef.current = null
    // stop playback
    for (const s of playingSourcesRef.current) {
      try { s.stop() } catch {}
    }
    playingSourcesRef.current.clear()
    fillerSourcesRef.current.clear()
    fillerPlayingRef.current = false
    // close contexts
    const ac = audioCtxRef.current
    audioCtxRef.current = null
    if (ac) { try { void ac.close() } catch {} }
    const pc = playCtxRef.current
    playCtxRef.current = null
    if (pc) { try { void pc.close() } catch {} }
  }, [])

  const closeWs = useCallback(() => {
    const ws = wsRef.current
    wsRef.current = null
    if (ws) {
      try { ws.onclose = null; ws.onerror = null; ws.onmessage = null; ws.close() } catch {}
    }
  }, [])

  const doClose = useCallback(() => {
    if (closedRef.current) return
    closedRef.current = true
    closeWs()
    cleanupAudio()
    onClose()
  }, [cleanupAudio, closeWs, onClose])

  const stopPlayback = useCallback(() => {
    for (const s of playingSourcesRef.current) {
      try { s.stop() } catch {}
    }
    playingSourcesRef.current.clear()
    fillerSourcesRef.current.clear()
    fillerPlayingRef.current = false
    const ctx = playCtxRef.current
    if (ctx) {
      playQueueTimeRef.current = ctx.currentTime
    }
  }, [])

  const stopFiller = useCallback(() => {
    for (const s of fillerSourcesRef.current) {
      try { s.stop() } catch {}
      playingSourcesRef.current.delete(s)
    }
    fillerSourcesRef.current.clear()
    fillerPlayingRef.current = false
    const ctx = playCtxRef.current
    if (ctx) {
      playQueueTimeRef.current = ctx.currentTime + JITTER_BUFFER_S
    }
  }, [])

  const playPcmBase64 = useCallback(async (b64: string, filler: boolean) => {
    try {
      let ctx = playCtxRef.current
      if (!ctx) {
        ctx = new AudioContext({ sampleRate: targetRateRef.current })
        playCtxRef.current = ctx
      }
      if (ctx.state === 'suspended') {
        try { await ctx.resume() } catch {}
      }
      if (!filler) {
        if (fillerPlayingRef.current) stopFiller()
        if (DEBUG && !playbackStartedSentRef.current) {
          playbackStartedSentRef.current = true
          const ws = wsRef.current
          if (ws && ws.readyState === WebSocket.OPEN) {
            ws.send(JSON.stringify({ type: 'playback_started' }))
          }
        }
      } else {
        fillerPlayingRef.current = true
      }
      const int16 = base64ToInt16(b64)
      const float32 = new Float32Array(int16.length)
      for (let i = 0; i < int16.length; i++) float32[i] = int16[i] / 32768
      const buffer = ctx.createBuffer(1, float32.length, targetRateRef.current)
      buffer.getChannelData(0).set(float32)
      const source = ctx.createBufferSource()
      source.buffer = buffer
      source.connect(ctx.destination)
      const startAt = Math.max(ctx.currentTime + JITTER_BUFFER_S, playQueueTimeRef.current)
      source.start(startAt)
      playQueueTimeRef.current = startAt + buffer.duration
      playingSourcesRef.current.add(source)
      if (filler) fillerSourcesRef.current.add(source)
      source.onended = () => {
        playingSourcesRef.current.delete(source)
        fillerSourcesRef.current.delete(source)
      }
    } catch (e) {
      console.error('playback error', e)
    }
  }, [stopFiller])

  const attachSources = useCallback((items: SourceItem[]) => {
    if (!Array.isArray(items) || items.length === 0) return
    setEntries((prev) => {
      const idx = [...prev].reverse().findIndex((e) => e.role === 'assistant')
      if (idx === -1) return prev
      const pos = prev.length - 1 - idx
      const existing = prev[pos].sources || []
      const merged = [...existing]
      for (const s of items) {
        if (s?.url && !merged.some((x) => x.url === s.url)) merged.push(s)
      }
      return [...prev.slice(0, pos), { ...prev[pos], sources: merged }, ...prev.slice(pos + 1)]
    })
  }, [])

  const start = useCallback(async () => {
    if (!secure) {
      setVoiceState('error', 'Микрофон недоступен')
      setErrorText('Голосовой режим требует защищённого соединения (HTTPS) или localhost.')
      return
    }

    setVoiceState('connecting', 'Подключение…')
    setErrorText(null)
    resetTranscript()

    try {
      // Sample rate comes from backend config (VOICE_SAMPLE_RATE)
      try {
        const cfgRes = await fetch('/api/config')
        if (cfgRes.ok) {
          const cfg = await cfgRes.json()
          if (typeof cfg.voice_sample_rate === 'number' && cfg.voice_sample_rate >= 8000) {
            targetRateRef.current = cfg.voice_sample_rate
          }
        }
      } catch {}
      const targetRate = targetRateRef.current

      // Prepare playback context on user gesture (overlay opened by click)
      const playCtx = new AudioContext({ sampleRate: targetRate })
      playCtxRef.current = playCtx
      if (playCtx.state === 'suspended') {
        try { await playCtx.resume() } catch {}
      }
      playQueueTimeRef.current = playCtx.currentTime

      // Mic
      const stream = await navigator.mediaDevices.getUserMedia({
        audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
      })
      streamRef.current = stream

      // Capture context (try target rate, fallback to default)
      let audioCtx: AudioContext
      try {
        audioCtx = new AudioContext({ sampleRate: targetRateRef.current })
      } catch {
        audioCtx = new AudioContext()
      }
      audioCtxRef.current = audioCtx
      if (audioCtx.state === 'suspended') {
        try { await audioCtx.resume() } catch {}
      }

      // Worklet загружается с того же origin (CSP default-src 'self' не разрешает blob:)
      await audioCtx.audioWorklet.addModule('/pcm-processor.js')

      const worklet = new AudioWorkletNode(audioCtx, 'pcm-processor', {
        processorOptions: { targetRate: targetRateRef.current, chunkMs: CHUNK_MS },
      })
      workletRef.current = worklet

      // WS
      const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
      const wsUrl = `${proto}//${window.location.host}/api/voice${DEBUG ? '?debug=1' : ''}`
      const ws = new WebSocket(wsUrl)
      wsRef.current = ws

      worklet.port.onmessage = (ev) => {
        const data = ev.data
        if (!data || data.type !== 'chunk') return
        if (mutedRef.current) return
        const wsNow = wsRef.current
        if (!wsNow || wsNow.readyState !== WebSocket.OPEN) return
        // Resample if needed
        const inputRate = data.inputRate as number
        const samples = new Float32Array(data.samples as ArrayBuffer)
        const resampled = resampleToTarget(samples, inputRate, targetRateRef.current)
        const pcm16 = floatTo16BitPCM(resampled)
        const b64 = int16ToBase64(pcm16)
        wsNow.send(JSON.stringify({ type: 'audio', data: b64 }))
      }

      const source = audioCtx.createMediaStreamSource(stream)
      sourceRef.current = source
      source.connect(worklet)
      // Don't connect worklet to destination to avoid echo

      ws.onopen = () => {
        // wait for ready
      }

      ws.onmessage = async (ev) => {
        let msg: any
        try { msg = JSON.parse(ev.data) } catch { return }
        switch (msg.type) {
          case 'ready':
            setVoiceState('listening', 'Слушаю вас')
            // Передаём контекст текстового диалога при открытии голосового режима
            if (ws.readyState === WebSocket.OPEN) {
              ws.send(JSON.stringify({ type: 'context', messages: initialMessages }))
            }
            break
          case 'user_speech_started':
            // Barge-in: прерываем филлер/ответ, но сохраняем предыдущие реплики диалога
            stopPlayback()
            playbackStartedSentRef.current = false
            newAssistantTurnRef.current = true
            turnAssistantRef.current = ''
            turnSourcesRef.current = []
            setTiming(null)
            setVoiceState('listening', 'Слушаю вас')
            break
          case 'user_transcript': {
            const text = (msg.text || '').trim()
            if (text) {
              const id = ++entryIdRef.current
              setEntries((prev) => [...prev, { id, role: 'user', text }])
              turnUserRef.current = text
              newAssistantTurnRef.current = true
            }
            break
          }
          case 'searching':
            setVoiceState('thinking', 'Ищу информацию…')
            break
          case 'answer_started':
            playbackStartedSentRef.current = false
            setVoiceState('speaking', 'Отвечаю…')
            break
          case 'assistant_text_delta': {
            const delta = msg.delta || ''
            if (!delta) break
            // Каждый новый ответ ассистента — отдельная реплика, не продолжение предыдущей
            const forceNew = newAssistantTurnRef.current
            newAssistantTurnRef.current = false
            turnAssistantRef.current += delta
            const id = ++entryIdRef.current
            setEntries((prev) => {
              const last = prev[prev.length - 1]
              if (forceNew || !last || last.role !== 'assistant') {
                return [...prev, { id, role: 'assistant', text: delta }]
              }
              return [...prev.slice(0, -1), { ...last, text: last.text + delta }]
            })
            setVoiceState('speaking', 'Отвечаю…')
            break
          }
          case 'audio':
            if (msg.data) {
              const filler = Boolean(msg.filler)
              if (!filler) setVoiceState('speaking', 'Отвечаю…')
              void playPcmBase64(msg.data, filler)
            }
            break
          case 'sources':
            turnSourcesRef.current = msg.items || []
            attachSources(turnSourcesRef.current)
            break
          case 'timing':
            if (DEBUG && msg.ms) setTiming(msg.ms)
            break
          case 'turn_done':
            if (msg.timing && DEBUG) setTiming(msg.timing)
            newAssistantTurnRef.current = true
            setVoiceState('listening', 'Слушаю вас')
            if (onTurnComplete && turnUserRef.current && turnAssistantRef.current) {
              onTurnComplete(turnUserRef.current, turnAssistantRef.current, turnSourcesRef.current)
              turnUserRef.current = ''
              turnAssistantRef.current = ''
              turnSourcesRef.current = []
            }
            break
          case 'error':
            setErrorText(msg.message || 'Ошибка голосового сервиса')
            setVoiceState('error', 'Ошибка')
            break
          default:
            break
        }
      }

      ws.onerror = () => {
        if (!closedRef.current) {
          setErrorText('Соединение с голосовым сервисом прервано.')
          setVoiceState('error', 'Ошибка соединения')
        }
      }

      ws.onclose = (ev) => {
        if (closedRef.current) return
        if (ev.code === 4401) {
          setErrorText('Сессия недействительна. Войдите снова.')
          setVoiceState('error', 'Требуется авторизация')
          return
        }
        if (ev.code === 4429) {
          setErrorText('Уже открыта другая голосовая сессия.')
          setVoiceState('error', 'Сессия уже активна')
          return
        }
        if (state !== 'error') {
          setErrorText('Соединение закрыто.')
          setVoiceState('error', 'Соединение закрыто')
        }
      }
    } catch (e: any) {
      console.error(e)
      if (e?.name === 'NotAllowedError' || e?.name === 'PermissionDeniedError') {
        setErrorText('Доступ к микрофону отклонён. Разрешите доступ к микрофону в браузере.')
      } else if (e?.name === 'NotFoundError') {
        setErrorText('Микрофон не найден.')
      } else {
        setErrorText('Не удалось запустить голосовой режим.')
      }
      setVoiceState('error', 'Ошибка')
      cleanupAudio()
      closeWs()
    }
  }, [attachSources, cleanupAudio, closeWs, playPcmBase64, secure, stopPlayback])

  const mutedRef = useRef(false)
  useEffect(() => { mutedRef.current = muted }, [muted])

  useEffect(() => {
    mountedRef.current = true
    void start()
    return () => {
      mountedRef.current = false
      closedRef.current = true
      closeWs()
      cleanupAudio()
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  useEffect(() => {
    const el = transcriptRef.current
    if (el) el.scrollTop = el.scrollHeight
  }, [entries])

  const sendWs = (obj: any) => {
    const ws = wsRef.current
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify(obj))
    }
  }

  const resetContext = () => {
    turnUserRef.current = ''
    turnAssistantRef.current = ''
    turnSourcesRef.current = []
    setEntries([])
    sendWs({ type: 'reset_context' })
    onResetContext?.()
  }

  const submitTextQuestion = (e?: React.FormEvent) => {
    e?.preventDefault()
    const text = textInput.trim()
    if (!text) return
    setTextInput('')
    const id = ++entryIdRef.current
    setEntries((prev) => [...prev, { id, role: 'user', text }])
    sendWs({ type: 'text_question', text })
  }

  const toggleMute = () => {
    const next = !muted
    setMuted(next)
    sendWs({ type: 'mute', value: next })
  }

  const reconnect = () => {
    closedRef.current = false
    closeWs()
    cleanupAudio()
    void start()
  }

  return (
    <div className={`voice-overlay ${state}`}>
      <span className="v-badge">Голосовой режим · демо</span>

      <div className="orb-wrap" aria-hidden="true">
        <div className="ring" />
        <div className="ring" />
        <div className="orb" />
      </div>

      <div className="v-status">{statusText}</div>

      <div className="v-transcript" ref={transcriptRef} aria-live="polite" aria-label="Расшифровка голосового диалога">
        {entries.length === 0 ? (
          <div className="v-empty">Начните говорить — здесь появится диалог</div>
        ) : (
          entries.map((e) => (
            <div key={e.id} className={`v-entry ${e.role}`}>
              <div className="who">{e.role === 'user' ? 'Вы' : 'Ассистент'}</div>
              <div className="text">{e.text}</div>
              {e.sources && e.sources.length > 0 && (
                <div className="src-row v-src-row" aria-label="Источники">
                  {e.sources.map((s) => (
                    <a
                      key={s.url}
                      className="src"
                      href={s.url}
                      target="_blank"
                      rel="noopener noreferrer"
                      title={s.title || sourceHost(s.url)}
                    >
                      <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" aria-hidden="true">
                        <path d="M10 13a5 5 0 0 0 7.54.54l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71" />
                        <path d="M14 11a5 5 0 0 0-7.54-.54l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71" />
                      </svg>
                      <span>{sourceHost(s.url)}</span>
                    </a>
                  ))}
                </div>
              )}
            </div>
          ))
        )}
      </div>

      {DEBUG && timing && <div className="v-timing">{formatTiming(timing)}</div>}
      {errorText && <div className="v-error" role="alert">{errorText}</div>}

      <div className="v-controls">
        <button
          className={`v-btn ${muted ? 'muted' : ''}`}
          onClick={toggleMute}
          aria-label={muted ? 'Включить микрофон' : 'Выключить микрофон'}
          title={muted ? 'Включить микрофон' : 'Выключить микрофон'}
          disabled={state === 'connecting' || state === 'error'}
        >
          {muted ? (
            <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" aria-hidden="true">
              <path d="M9 9v2a3 3 0 0 0 5.12 2.12M15 9.34V6a3 3 0 0 0-5.94-.6" />
              <path d="M17 16.95A7 7 0 0 1 5 11v-1m14 0v1a7 7 0 0 1-.11 1.23" />
              <path d="M12 18v3M3 3l18 18" />
            </svg>
          ) : (
            <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" aria-hidden="true">
              <rect x="9" y="3" width="6" height="11" rx="3" />
              <path d="M5 11a7 7 0 0 0 14 0M12 18v3" />
            </svg>
          )}
        </button>

        {state === 'error' && secure && (
          <button className="v-btn reconnect" onClick={reconnect} aria-label="Переподключиться" title="Переподключиться">
            <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" aria-hidden="true">
              <path d="M21 12a9 9 0 1 1-2.64-6.36" />
              <path d="M21 3v6h-6" />
            </svg>
          </button>
        )}

        <button className="v-btn end" onClick={doClose} aria-label="Завершить" title="Завершить">
          <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" aria-hidden="true">
            <path d="M3 14c6-5 12-5 18 0l-2.5 3-4-2v-3.2c-1.7-.5-3.3-.5-5 0V15l-4 2L3 14z" />
          </svg>
        </button>

        <button
          className="v-btn new-topic"
          onClick={resetContext}
          aria-label="Новая тема"
          title="Новая тема"
        >
          <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" aria-hidden="true">
            <path d="M4 4h16v16H4z" />
            <path d="M12 8v8M8 12h8" />
          </svg>
        </button>
      </div>

      <form className="v-text-form" onSubmit={submitTextQuestion}>
        <input
          type="text"
          className="v-text-input"
          placeholder="Напишите вопрос, если не хотите говорить"
          value={textInput}
          onChange={(e) => setTextInput(e.target.value)}
          disabled={state === 'connecting' || state === 'error'}
        />
        <button className="v-text-send" type="submit" aria-label="Отправить" disabled={!textInput.trim() || state === 'connecting' || state === 'error'}>
          →
        </button>
      </form>

      <p className="v-hint">
        Чтобы ассистент слышал вас — говорите после сигнала. Для лучшей работы используйте наушники.
        {!secure && <><br /><strong>Голосовой режим доступен только по HTTPS или на localhost.</strong></>}
      </p>
    </div>
  )
}
