package com.kyrex.watch

import android.media.AudioAttributes
import android.media.MediaPlayer
import java.io.File

enum class Output { SILENT, SHARED, SYSTEM, UNAVAILABLE }

fun outputFor(spoken: Boolean, enabled: Boolean, engine: String?, configured: Boolean): Output =
    when {
        !spoken || !enabled -> Output.SILENT
        engine == "device" -> Output.SYSTEM
        // Legacy wire marker for all Kyrex hosted speech providers.
        engine == "openai" && configured -> Output.SHARED
        else -> Output.UNAVAILABLE
    }

/** Main thread only. The player duplicates the file descriptor before preparation. */
class ReplyPlayer {
    private var player: MediaPlayer? = null

    fun stop() {
        val old = player
        player = null
        old?.release()
    }

    fun play(file: File, done: () -> Unit, failed: () -> Unit) {
        stop()
        try {
            val audio = MediaPlayer()
            player = audio
            audio.setAudioAttributes(AudioAttributes.Builder()
                .setUsage(AudioAttributes.USAGE_MEDIA)
                .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH).build())
            file.inputStream().use { audio.setDataSource(it.fd) }
            audio.setOnPreparedListener {
                if (player === it) try { it.start() } catch (_: Exception) { stop(); failed() }
            }
            audio.setOnCompletionListener { if (player === it) { stop(); done() } }
            audio.setOnErrorListener { source, _, _ ->
                if (player === source) { stop(); failed() }
                true
            }
            audio.prepareAsync()
        } catch (_: Exception) {
            stop()
            failed()
        } finally {
            file.delete()
        }
    }
}
