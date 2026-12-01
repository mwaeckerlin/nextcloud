(() => {
  const until = async (read, accepts, timeout) => {
    const deadline = performance.now() + timeout
    while (true) {
      const value = await read()
      if (accepts(value)) return value
      if (performance.now() >= deadline) break
      // RTP counters expose no change event; retry until the bounded media deadline.
      await new Promise(resolve => setTimeout(resolve, 100))
    }
    throw new Error('Janus did not forward decoded audio and video before the media deadline')
  }

  const gather = async (peer, timeout) => {
    if (peer.iceGatheringState === 'complete') return
    await new Promise((resolve, reject) => {
      const deadline = setTimeout(() => {
        peer.removeEventListener('icegatheringstatechange', changed)
        reject(new Error('The browser did not finish gathering ICE candidates'))
      }, timeout)
      const changed = () => {
        if (peer.iceGatheringState === 'complete') {
          clearTimeout(deadline)
          peer.removeEventListener('icegatheringstatechange', changed)
          resolve()
        }
      }
      peer.addEventListener('icegatheringstatechange', changed)
      changed()
    })
  }

  class JanusSession {
    constructor(socket, timeout) {
      this.socket = socket
      this.timeout = timeout
      this.pending = new Map()
      this.sequence = 0
      this.session = null
      socket.addEventListener('message', event => {
        const response = JSON.parse(event.data)
        const waiting = this.pending.get(response.transaction)
        if (!waiting) return
        if (response.janus === 'ack' && !waiting.acceptsAck) return
        this.pending.delete(response.transaction)
        clearTimeout(waiting.deadline)
        const plugin = response.plugindata?.data
        response.janus === 'error' || plugin?.error_code
          ? waiting.reject(new Error(`Janus rejected the request with code ${response.error?.code ?? plugin.error_code}`))
          : waiting.resolve(response)
      })
      socket.addEventListener('close', () => {
        this.pending.forEach(waiting => {
          clearTimeout(waiting.deadline)
          waiting.reject(new Error('Janus closed a pending protocol request'))
        })
        this.pending.clear()
      })
    }

    static async connect(url, timeout) {
      // Janus opens its WebSocket transport after its plugins, so a refused connection is retried
      // once a second until the deadline of the whole connection
      const until = Date.now() + timeout
      let attempts = 0
      let socket
      for (;;) {
        socket = new WebSocket(url, 'janus-protocol')
        try {
          await new Promise((resolve, reject) => {
            const deadline = setTimeout(() => {
              socket.close()
              reject(new Error('Janus did not accept the WebSocket connection'))
            }, Math.max(1, Math.min(5000, until - Date.now())))
            socket.addEventListener('open', () => {
              clearTimeout(deadline)
              resolve()
            }, { once: true })
            socket.addEventListener('error', () => {
              clearTimeout(deadline)
              reject(new Error('The Janus WebSocket connection failed'))
            }, { once: true })
          })
          break
        } catch (error) {
          attempts += 1
          if (Date.now() + 1000 >= until) {
            throw new Error(`${error.message} (${attempts} attempts in ${Date.now() - (until - timeout)} ms, `
              + `last socket state ${socket.readyState})`)
          }
          await new Promise(resolve => setTimeout(resolve, 1000))
        }
      }
      const client = new JanusSession(socket, timeout)
      const created = await client.request({ janus: 'create' })
      client.session = created.data.id
      client.heartbeat = setInterval(() => {
        client.request({ janus: 'keepalive' }).catch(error => { client.failure = error })
      }, 20000)
      return client
    }

    request(message) {
      if (this.failure && message.janus !== 'destroy') return Promise.reject(this.failure)
      const transaction = `media-${++this.sequence}`
      return new Promise((resolve, reject) => {
        const deadline = setTimeout(() => {
          this.pending.delete(transaction)
          reject(new Error(`Janus timed out while processing ${message.janus}`))
        }, this.timeout)
        this.pending.set(transaction, { resolve, reject, deadline, acceptsAck: message.janus === 'keepalive' })
        this.socket.send(JSON.stringify({ ...message, transaction, ...(this.session ? { session_id: this.session } : {}) }))
      })
    }

    async attach() {
      const response = await this.request({ janus: 'attach', plugin: 'janus.plugin.videoroom' })
      return response.data.id
    }

    message(handle, body, jsep) {
      return this.request({ janus: 'message', handle_id: handle, body, ...(jsep ? { jsep } : {}) })
    }

    async close() {
      clearInterval(this.heartbeat)
      try {
        if (this.socket.readyState === WebSocket.OPEN) await this.request({ janus: 'destroy' })
      } finally {
        this.socket.close()
      }
    }
  }

  const audioStats = async (publisher, subscriber) => {
    const sent = [...(await publisher.getStats()).values()].filter(stat => stat.type === 'outbound-rtp')
    const received = [...(await subscriber.getStats()).values()].filter(stat => stat.type === 'inbound-rtp')
    return {
      sentBytes: sent.filter(stat => stat.kind === 'audio').reduce((sum, stat) => sum + (stat.bytesSent ?? 0), 0),
      receivedBytes: received.filter(stat => stat.kind === 'audio').reduce((sum, stat) => sum + (stat.bytesReceived ?? 0), 0),
      receivedSamples: received.filter(stat => stat.kind === 'audio').reduce((sum, stat) => sum + (stat.totalSamplesReceived ?? 0), 0),
      audioEnergy: received.filter(stat => stat.kind === 'audio').reduce((sum, stat) => sum + (stat.totalAudioEnergy ?? 0), 0),
      sentVideoBytes: sent.filter(stat => stat.kind === 'video').reduce((sum, stat) => sum + (stat.bytesSent ?? 0), 0),
      receivedVideoBytes: received.filter(stat => stat.kind === 'video').reduce((sum, stat) => sum + (stat.bytesReceived ?? 0), 0),
      framesDecoded: received.filter(stat => stat.kind === 'video').reduce((sum, stat) => sum + (stat.framesDecoded ?? 0), 0),
    }
  }

  window.runJanusMediaProbe = async ({ url, timeout }) => {
    const client = await JanusSession.connect(url, timeout)
    const publisher = new RTCPeerConnection({ iceServers: [] })
    const subscriber = new RTCPeerConnection({ iceServers: [] })
    const media = document.createElement('video')
    const receivedStream = new MediaStream()
    media.autoplay = true
    media.playsInline = true
    media.srcObject = receivedStream
    document.body.append(media)
    subscriber.addEventListener('track', event => {
      receivedStream.addTrack(event.track)
    })
    let stream
    let room
    let publisherHandle
    try {
      publisherHandle = await client.attach()
      const created = await client.message(publisherHandle, {
        request: 'create', is_private: true, audiocodec: 'opus', videocodec: 'vp8', publishers: 2,
      })
      room = created.plugindata.data.room
      if (!room) throw new Error('Janus created no video room')
      const joined = await client.message(publisherHandle, {
        request: 'join', ptype: 'publisher', room, display: 'audio-source',
      })
      const feed = joined.plugindata.data.id
      stream = await navigator.mediaDevices.getUserMedia({
        audio: true, video: { width: 320, height: 240, frameRate: 15 },
      })
      stream.getTracks().forEach(track => publisher.addTrack(track, stream))
      await publisher.setLocalDescription(await publisher.createOffer())
      await gather(publisher, timeout)
      const configured = await client.message(publisherHandle,
        { request: 'publish', audio: true, video: true }, publisher.localDescription)
      if (configured.jsep?.type !== 'answer') throw new Error('Janus returned no publisher SDP answer')
      await publisher.setRemoteDescription(configured.jsep)
      const subscriberHandle = await client.attach()
      // the room lists the feed once the media connection of the publisher is up, which takes longer on a
      // slow machine; until then Janus answers with code 428, no such feed
      const joinUntil = Date.now() + timeout
      let subscription
      for (;;) {
        try {
          subscription = await client.message(subscriberHandle, {
            request: 'join', ptype: 'subscriber', room, streams: [{ feed }],
          })
          break
        } catch (error) {
          if (!String(error.message).includes('code 428') || Date.now() >= joinUntil) throw error
          await new Promise(resolve => setTimeout(resolve, 500))
        }
      }
      if (subscription.jsep?.type !== 'offer') throw new Error('Janus returned no subscriber SDP offer')
      await subscriber.setRemoteDescription(subscription.jsep)
      await subscriber.setLocalDescription(await subscriber.createAnswer())
      await gather(subscriber, timeout)
      await client.message(subscriberHandle, { request: 'start', room }, subscriber.localDescription)
      const measured = await until(() => audioStats(publisher, subscriber),
        stats => stats.sentBytes > 0 && stats.receivedBytes > 0 && stats.receivedSamples > 0 && stats.audioEnergy > 0
          && stats.sentVideoBytes > 0 && stats.receivedVideoBytes > 0 && stats.framesDecoded > 0, timeout)
      if (client.failure) throw client.failure
      await client.message(publisherHandle, { request: 'destroy', room })
      room = null
      return measured
    } finally {
      publisher.close()
      subscriber.close()
      stream?.getTracks().forEach(track => track.stop())
      receivedStream.getTracks().forEach(track => track.stop())
      media.remove()
      try {
        if (room && publisherHandle) await client.message(publisherHandle, { request: 'destroy', room })
      } finally {
        await client.close()
      }
    }
  }
})()
