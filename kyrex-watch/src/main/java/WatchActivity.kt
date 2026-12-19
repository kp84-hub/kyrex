package com.kyrex.watch

import android.Manifest
import android.app.Activity
import android.content.Intent
import android.content.pm.PackageManager
import android.content.res.ColorStateList
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.graphics.drawable.RippleDrawable
import com.kyrex.voice.CloudVoice
import android.os.*
import android.speech.*
import android.speech.tts.*
import android.text.InputType
import android.view.Gravity
import android.view.WindowManager
import android.widget.*
import com.kyrex.voice.VoiceAccount
import com.kyrex.watch.Conversation.Stage.*
import java.util.concurrent.*

class WatchActivity : Activity() {
    private val account by lazy { VoiceAccount(applicationContext) }
    private val main = Handler(Looper.getMainLooper())
    private val pool = Executors.newScheduledThreadPool(3)
    private val flow = Conversation()
    @Volatile private var activeId = -1L
    private var visible = false
    private var version = 0
    private var lease = ""
    private var pulse: ScheduledFuture<*>? = null
    private var mic: SpeechRecognizer? = null
    private var speaker: TextToSpeech? = null
    private lateinit var dock: LinearLayout
    private val player = ReplyPlayer()
    private var engine: String? = null
    private var configured = false
    private var ready = false
    private var continuous = true
    private var aloud = true
    private var reply = ""
    private lateinit var page: LinearLayout
    private lateinit var scroll: ScrollView

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        window.addFlags(WindowManager.LayoutParams.FLAG_SECURE)
        page = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER_HORIZONTAL
            setPadding(dp(23), dp(30), dp(23), dp(38))
        }
        scroll = ScrollView(this).apply { addView(page) }
        continuous = getPreferences(MODE_PRIVATE).getBoolean("follow", true)
        aloud = getPreferences(MODE_PRIVATE).getBoolean("aloud", true)
        dock = LinearLayout(this).apply { gravity = Gravity.CENTER }
        setContentView(LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            background = GradientDrawable(GradientDrawable.Orientation.TOP_BOTTOM,
                intArrayOf(0xff092333.toInt(), 0xff020911.toInt(), 0xff000000.toInt()))
            addView(scroll, LinearLayout.LayoutParams(-1, 0, 1f))
            addView(dock, -1, -2)
        })
        speaker = TextToSpeech(this) { status -> main.post { ready = status == TextToSpeech.SUCCESS } }
        speaker?.setOnUtteranceProgressListener(object : UtteranceProgressListener() {
            override fun onStart(id: String) {}
            override fun onError(id: String) { main.post { if (flow.current(id.toLong())) end("Read reply below") } }
            override fun onDone(id: String) { finished(id.toLong()) }
        })
    }

    private fun dp(n: Int) = (n * resources.displayMetrics.density).toInt()
    private fun shape(fill: Int, stroke: Int = 0) = GradientDrawable().apply {
        cornerRadius = dp(48).toFloat()
        setColor(fill)
        if (stroke != 0) setStroke(dp(1), stroke)
    }

    private fun clear() {
        page.removeAllViews()
        scroll.scrollTo(0, 0)
        dock.removeAllViews()
        page.setPadding(dp(20), dp(21), dp(20), dp(35))
    }

    private fun header(title: String, home: Boolean = false) {
        val row = LinearLayout(this).apply { gravity = Gravity.CENTER }
        val edge = dp(if (home) 36 else 24)
        row.addView(ImageView(this).apply { setImageResource(R.drawable.kyrex_mark) }, edge, edge)
        row.addView(TextView(this).apply {
            setPadding(dp(5), 0, 0, 0)
            text = title
            textSize = if (home) 20f else 13f
            typeface = Typeface.create("sans-serif-medium", Typeface.NORMAL)
            setTextColor(0xff78e7ff.toInt())
        })
        page.addView(row, -1, -2)
    }

    private fun screen(title: String) {
        clear()
        if (title.length <= 16) header(title) else label(title, true)
    }

    private fun label(value: String, accent: Boolean = false) {
        page.addView(TextView(this).apply {
            text = value
            gravity = Gravity.CENTER
            textSize = if (accent) 14f else 15f
            setLineSpacing(dp(1).toFloat(), 1f)
            setTextColor(if (accent) 0xff78e7ff.toInt() else 0xffeff6ff.toInt())
            setPadding(0, dp(5), 0, dp(5))
        }, -1, -2)
    }

    private fun pill(name: String, primary: Boolean = false, stop: Boolean = false, action: () -> Unit) =
        Button(this).apply {
            isAllCaps = false
            text = name
            textSize = 14f
            typeface = Typeface.create("sans-serif-medium", Typeface.NORMAL)
            minWidth = 0
            minimumWidth = 0
            minHeight = dp(48)
            minimumHeight = dp(48)
            setPadding(dp(4), 0, dp(4), 0)
            setTextColor(when {
                primary -> 0xff001f2d.toInt()
                stop -> 0xffffc1bd.toInt()
                else -> 0xffe0eeff.toInt()
            })
            val base = when {
                primary -> shape(0xff64defa.toInt())
                stop -> shape(0xff361e25.toInt(), 0xff68373e.toInt())
                else -> shape(0xff152839.toInt(), 0xff243e51.toInt())
            }
            background = RippleDrawable(ColorStateList.valueOf(0x408abaff), base, null)
            stateListAnimator = null
            setOnClickListener { action() }
        }

    private fun button(name: String, action: () -> Unit) {
        page.addView(pill(name, name in listOf("Send", "Pair", "Move here"), action = action),
            LinearLayout.LayoutParams(-1, -2).apply { topMargin = dp(5) })
    }

    private fun options() {
        screen("Settings")
        button(if (continuous) "Follow-ups on" else "Follow-ups off") {
            continuous = !continuous
            getPreferences(MODE_PRIVATE).edit().putBoolean("follow", continuous).apply()
            options()
        }
        button(if (aloud) "Speaker on" else "Speaker off") {
            aloud = !aloud
            getPreferences(MODE_PRIVATE).edit().putBoolean("aloud", aloud).apply()
            options()
        }
        label("Choose a reply voice in Chat → Connections → Voice.")
        button("Unlink") {
            screen("Forget this watch?")
            label("Also revoke it in Connections.")
            button("Forget") { account.forget(); reply = ""; home() }
            button("Back") { options() }
        }
        button("Back") { home() }
    }

    private fun input(h: String, pairing: Boolean = false) = EditText(this).apply {
        hint = h
        isSingleLine = true
        isSaveEnabled = false
        inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_FLAG_NO_SUGGESTIONS
        if (pairing) {
            importantForAutofill = android.view.View.IMPORTANT_FOR_AUTOFILL_NO
            imeOptions = android.view.inputmethod.EditorInfo.IME_FLAG_NO_PERSONALIZED_LEARNING
            filters = arrayOf(android.text.InputFilter.LengthFilter(32),
                android.text.InputFilter { src, start, end, _, _, _ ->
                    src.subSequence(start, end).toString().replace(Regex("[^a-zA-Z0-9_-]"), "")
                })
            transformationMethod = android.text.method.PasswordTransformationMethod.getInstance()
        }
        page.addView(this, -1, -2)
    }

    override fun onResume() {
        super.onResume()
        visible = true
        if (page.childCount == 0) home()
    }
    override fun onPause() {
        visible = false
        if (flow.stage != IDLE) end("Stopped. Check Recent before repeating.")
        super.onPause()
    }
    override fun onStop() {
        reply = ""
        version++
        if (account.linked()) page.removeAllViews()
        super.onStop()
    }
    override fun onDestroy() {
        speaker?.shutdown()
        pool.shutdown()
        super.onDestroy()
    }

    private fun home(note: String = "") {
        version++
        if (!account.linked()) {
            screen("Pair Kyrex")
            if (note.isNotEmpty()) label(note)
            label("Use your Chat HTTPS address and Voice code from Connections.")
            val server = input("https://…")
            val code = input("Pairing code", true)
            button("Pair") {
                val url = server.text.toString()
                val token = code.text.toString().trim()
                if (token.length != 32) { code.error = "Enter all 32 characters"; return@button }
                code.text.clear()
                screen("Linking…")
                pool.execute {
                    val result = runCatching { account.pair(url, token) }
                    main.post { if (!isDestroyed) home(if (result.isSuccess) "Linked" else "Check address and use a fresh code.") }
                }
            }
            return
        }
        clear()
        header("Kyrex", home = true)
        if (note.isNotBlank()) label(note, true)
        if (reply.isNotBlank()) label(reply)
        val talk = pill("Talk", primary = true) {
            if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED)
                requestPermissions(arrayOf(Manifest.permission.RECORD_AUDIO), 1)
            else connect(null)
        }
        talk.setCompoundDrawablesRelativeWithIntrinsicBounds(R.drawable.mic, 0, 0, 0)
        talk.setPadding(dp(18), 0, dp(30), 0)
        talk.textSize = 17f
        page.addView(talk, LinearLayout.LayoutParams(dp(120), dp(56)).apply { topMargin = dp(7) })
        val row = LinearLayout(this)
        row.addView(pill("Type") {
            screen("Ask Kyrex")
            val question = input("Message")
            button("Send") { question.text.toString().trim().takeIf { it.isNotBlank() }?.let { connect(it) } }
            button("Cancel") { home() }
        }, LinearLayout.LayoutParams(0, -2, 1f))
        row.addView(pill("Recent") { recent() }, LinearLayout.LayoutParams(0, -2, 1f).apply { leftMargin = dp(5) })
        page.addView(row, LinearLayout.LayoutParams(-1, -2).apply { topMargin = dp(7) })
        button("Review approval") { connect("review approval") }
        button("Settings") { options() }
    }

    private fun recent() {
        screen("Loading…")
        val stamp = ++version
        button("Back") { home() }
        pool.execute {
            val messages = runCatching { account.watchSession().getJSONArray("messages") }.getOrNull()
            main.post {
                if (stamp != version || !visible) return@post
                screen("Recent")
                button("Back") { home() }
                if (messages == null) label("Check connection or pair again.")
                else for (i in messages.length()-1 downTo 0) {
                    val item = messages.optJSONObject(i) ?: continue
                    val role = item.optString("role")
                    val text = item.opt("content") as? String ?: continue
                    if (role !in listOf("user","assistant") || text.isBlank()) continue
                    label(if (role == "user") "You" else "Kyrex", true)
                    label(VoiceAccount.spokenText(text))
                }
            }
        }
    }

    private fun busy(title: String) {
        screen(title)
        page.setPadding(dp(19), dp(18), dp(19), dp(5))
        val stop = pill("■  Stop", stop = true) {
            end(if (flow.stage == WAITING) "Stopped here. Check Recent." else "Stopped")
        }
        dock.addView(stop, LinearLayout.LayoutParams(dp(92), -2).apply { bottomMargin = dp(12) })
    }
    private fun connect(typed: String?, move: Boolean = false) {
        if (!visible || flow.stage != IDLE) return
        val id = flow.begin()
        activeId = id
        scroll.keepScreenOn = true
        reply = ""
        busy("Connecting…")
        pool.execute {
            val session = runCatching { account.watchSession() }.getOrNull()
            val settings = session?.optJSONObject("settings")
            val active = if (move) null else session?.optJSONObject("active_device")?.optString("name")
            if (active != null) {
                main.post {
                    if (!flow.current(id)) return@post
                    end()
                    screen("Move voice here?")
                    label("This stops listening on " + active.take(60) + ".")
                    button("Move here") { connect(typed, true) }
                    button("Cancel") { home() }
                }
                return@execute
            }
            if (activeId != id || pool.isShutdown) return@execute
            val key = runCatching { account.claimWatch(move) }.getOrNull()
            main.post {
                if (!flow.advance(id, CONNECTING, LISTENING)) {
                    if (key != null) release(key)
                    return@post
                }
                if (key == null) { end("Couldn’t connect. Check pairing and active voice."); return@post }
                engine = settings?.optString("engine")
                configured = settings?.optBoolean("speech_configured") == true
                lease = key
                pulse = pool.scheduleWithFixedDelay({
                    try { account.renew(key) } catch (_: Exception) {
                        main.post { if (lease == key) end("Voice disconnected. Check Recent.") }
                    }
                }, 15, 15, TimeUnit.SECONDS)
                if (typed == null) listen(id) else submit(id, typed, typed == "review approval")
            }
        }
    }

    private fun listen(id: Long) {
        if (!visible || checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED || !SpeechRecognizer.isRecognitionAvailable(this)) { end("Voice input unavailable. Tap Type."); return }
        busy("Listening…")
        if (reply.isNotBlank()) label(reply)
        val recognizer = SpeechRecognizer.createSpeechRecognizer(this)
        mic = recognizer
        recognizer.setRecognitionListener(object : RecognitionListener {
            override fun onResults(results: Bundle) {
                val text = results.getStringArrayList(SpeechRecognizer.RESULTS_RECOGNITION)?.firstOrNull().orEmpty().trim()
                submit(id, text, true)
            }
            override fun onError(error: Int) { if (flow.current(id) && flow.stage == LISTENING) end("Mic stopped. Tap Talk or Type.") }
            override fun onReadyForSpeech(params: Bundle?) {}
            override fun onBeginningOfSpeech() {}
            override fun onRmsChanged(rmsdB: Float) {}
            override fun onBufferReceived(buffer: ByteArray?) {}
            override fun onEndOfSpeech() {}
            override fun onPartialResults(partialResults: Bundle?) {}
            override fun onEvent(eventType: Int, params: Bundle?) {}
        })
        recognizer.startListening(Intent(RecognizerIntent.ACTION_RECOGNIZE_SPEECH)
            .putExtra(RecognizerIntent.EXTRA_LANGUAGE_MODEL, RecognizerIntent.LANGUAGE_MODEL_FREE_FORM))
        main.postDelayed({ if (flow.current(id) && flow.stage == LISTENING) end("Paused") }, 25000)
    }

    private fun submit(id: Long, text: String, spoken: Boolean) {
        if (!flow.advance(id, LISTENING, WAITING)) return
        mic?.destroy()
        mic = null
        if (text.isBlank() || (spoken && Conversation.stopWord(text))) { end(); return }
        busy("Thinking…")
        label(text)
        val key = lease
        pool.execute {
            if (activeId != id) return@execute
            val answer = runCatching { account.ask(text, key) }.getOrNull()
            main.post {
                if (!flow.advance(id, WAITING, SPEAKING)) return@post
                if (answer == null) { end("Check Recent before retrying."); return@post }
                reply = answer
                if (text == "review approval" && answer.startsWith("Approval needed.") && answer.endsWith("say confirm approval to proceed.")) {
                    screen("Review")
                    label(answer.substringBeforeLast("After the tone,"))
                    button("Leave pending") { end() }
                    button("Confirm approval") {
                        val next = flow.follow(id) ?: return@button
                        activeId = next
                        submit(next, "confirm approval", false)
                    }
                    main.postDelayed({ if (flow.current(id)) end("Review closed") }, 60000)
                    return@post
                }
                when (outputFor(spoken, aloud, engine, configured)) {
                    Output.SILENT -> { end(); return@post }
                    Output.UNAVAILABLE -> { end("Check Voice settings"); return@post }
                    Output.SYSTEM -> {
                        busy("Watch voice")
                        label(reply)
                        if (!ready || speaker?.speak(reply, TextToSpeech.QUEUE_FLUSH, null, id.toString()) != TextToSpeech.SUCCESS)
                            end("Audio unavailable")
                    }
                    Output.SHARED -> {
                        busy("Kyrex")
                        label(reply)
                        speakShared(id, answer, key)
                    }
                }
                main.postDelayed({ if (flow.current(id) && flow.stage == SPEAKING) end() }, 180000)
            }
        }
    }

    private fun speakShared(id: Long, answer: String, key: String) {
        pool.execute {
            if (activeId != id) return@execute
            val audio = runCatching { CloudVoice(applicationContext).render(answer, key) }.getOrNull()
            main.post {
                if (!visible || !flow.current(id) || lease != key) {
                    audio?.delete()
                } else if (audio == null) {
                    end("Kyrex audio unavailable")
                } else {
                    player.play(audio, { finished(id) }, { end("Playback failed") })
                }
            }
        }
    }

    private fun finished(id: Long) {
        main.postDelayed({
            if (!visible || !flow.current(id)) return@postDelayed
            if (continuous) flow.follow(id)?.let { activeId = it; listen(it) } else end()
        }, 450)
    }

    private fun release(key: String) {
        val task = Runnable { runCatching { account.release(key) } }
        if (pool.isShutdown) Thread(task).start() else pool.execute(task)
    }
    private fun end(note: String = "") {
        activeId = -1L
        flow.stop()
        pulse?.cancel(false)
        pulse = null
        mic?.destroy()
        mic = null
        player.stop()
        speaker?.stop()
        scroll.keepScreenOn = false
        val old = lease
        lease = ""
        if (old.isNotEmpty()) release(old)
        home(note)
    }
}
