/*
 * Sound effects.
 *
 * Volume goes through the Web Audio API (a GainNode). iPhone/iPad ignore `audio.volume` on
 * <audio> elements (it is read-only and always 1), so a plain-audio volume slider does nothing there.
 * Browsers without Web Audio fall back to <audio> elements.
 *
 * A sound is downloaded the first time it plays (then the browser keeps it for a year). They used to
 * be fetched, or re-checked, and decoded on every page: seven requests and 850 KB for mostly silence.
 *
 * iOS starts audio only after a user gesture: the context is resumed on the first tap/click/key.
 * Sounds use the "ambient" audio session where supported, so they mix with music instead of
 * stopping it and follow the iPhone's silent switch.
 */
class AudioManager {
    constructor() {
        // From the <script> tag (layout.html): the player's settings and each sound's versioned URL
        const data = document.currentScript.dataset;
        this.enabled = data.enabled !== 'false';
        this.volume = parseFloat(data.volume);
        if (isNaN(this.volume)) this.volume = 0.5;
        this.paths = {
            level_up: data.soundLevelUp,
            quest_complete: data.soundQuestComplete,
            notification: data.soundNotification,
            arise: data.soundArise,
            buy_item: data.soundBuyItem,
            timer_alarm: data.soundTimerAlarm,
            glitch_error: data.soundGlitchError,
        };
        this.buffers = {};   // Web Audio: decoded sounds
        this.elements = {};  // fallback: <audio> elements

        try {
            if (navigator.audioSession) navigator.audioSession.type = 'ambient';
        } catch (e) { /* not supported */ }

        const Ctx = window.AudioContext || window.webkitAudioContext;
        if (Ctx) {
            this.ctx = new Ctx();
            this.gain = this.ctx.createGain();
            this.gain.connect(this.ctx.destination);
            this._applyVolume();
            const unlock = () => this._resume();
            ['pointerdown', 'touchend', 'keydown'].forEach(ev =>
                document.addEventListener(ev, unlock, { capture: true, passive: true }));
        }
    }

    // Human hearing is logarithmic: squaring makes the linear slider feel even
    _level() {
        return Math.pow(Math.max(0, Math.min(1, this.volume)), 2);
    }

    _applyVolume() {
        if (!this.gain) return;
        this.gain.gain.cancelScheduledValues(this.ctx.currentTime);
        this.gain.gain.value = this._level();  // takes effect immediately, even on a sound already playing
    }

    _resume() {
        if (this.ctx && this.ctx.state !== 'running') return this.ctx.resume().catch(() => {});
        return Promise.resolve();
    }

    // True if audio can play right now. Before the first tap, browsers keep resume() pending until
    // the user interacts: don't wait for it, or the sound would play late on some unrelated tap.
    _canPlayNow() {
        if (this.ctx.state === 'running') return Promise.resolve(true);
        const timeout = new Promise(resolve => setTimeout(() => resolve(false), 250));
        return Promise.race([this._resume().then(() => this.ctx.state === 'running'), timeout]);
    }

    // Web Audio: a promise of the decoded sound, loading it the first time
    _buffer(name) {
        if (!this.buffers[name]) {
            this.buffers[name] = fetch(this.paths[name])
                .then(r => { if (!r.ok) throw new Error(`HTTP ${r.status}`); return r.arrayBuffer(); })
                .then(data => new Promise((resolve, reject) => this.ctx.decodeAudioData(data, resolve, reject)))
                .catch(err => {
                    console.log(`Audio load failed for ${name}:`, err);
                    delete this.buffers[name];   // try again next time
                    return null;
                });
        }
        return this.buffers[name];
    }

    // Fallback: the <audio> element, created the first time
    _element(name) {
        if (!this.elements[name]) this.elements[name] = new Audio(this.paths[name]);
        return this.elements[name];
    }

    play(name) {
        if (!this.enabled) return;
        if (!this.paths[name]) return console.warn(`Sound '${name}' not found.`);
        if (this.ctx) {
            Promise.all([this._buffer(name), this._canPlayNow()]).then(([buffer, canPlay]) => {
                if (!buffer || !canPlay) return;  // blocked until the first tap: skip, never play late
                const source = this.ctx.createBufferSource();
                source.buffer = buffer;
                source.connect(this.gain);
                source.start();
            }).catch(err => console.log(`Audio playback failed for ${name}:`, err));
            return;
        }
        const sound = this._element(name);
        sound.currentTime = 0;
        sound.volume = this._level();
        const playing = sound.play();
        if (playing) playing.catch(err => console.log(`Audio playback failed for ${name}:`, err));
    }

    // Called from a tap (e.g. starting the focus timer) so later sounds may play without one.
    // Also loads the sound, so it's ready even if the connection is gone by then.
    prime(name) {
        if (!this.paths[name]) return;
        if (this.ctx) {
            this._buffer(name);
            return this._resume();
        }
        const sound = this._element(name);
        sound.muted = true;  // `volume = 0` is ignored on iOS, `muted` is not
        sound.play().then(() => {
            sound.pause();
            sound.currentTime = 0;
            sound.muted = false;
        }).catch(() => { sound.muted = false; });
    }

    toggle() {
        this.enabled = !this.enabled;
        return this.enabled;
    }

    setVolume(vol) {
        this.volume = parseFloat(vol);
        if (isNaN(this.volume)) this.volume = 0.5;
        this._applyVolume();
    }
}

// Global Instance
window.audioManager = new AudioManager();
