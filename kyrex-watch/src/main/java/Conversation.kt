package com.kyrex.watch

/** Main-thread gate. Late recognizer callbacks may never replay a previous turn. */
class Conversation {
    enum class Stage { IDLE, CONNECTING, LISTENING, WAITING, SPEAKING }
    var stage = Stage.IDLE
        private set
    private var serial = 0L
    fun begin(): Long {
        check(stage == Stage.IDLE)
        stage = Stage.CONNECTING
        return ++serial
    }
    fun current(id: Long) = serial == id && stage != Stage.IDLE
    fun advance(id: Long, from: Stage, to: Stage): Boolean {
        if (!current(id) || stage != from) return false
        stage = to
        return true
    }
    fun stop() { serial++; stage = Stage.IDLE }
    fun follow(id: Long): Long? {
        if (!current(id) || stage != Stage.SPEAKING) return null
        stage = Stage.LISTENING
        return ++serial
    }
    companion object {
        fun stopWord(text: String) = text.trim().trimEnd('.', '!', '?').lowercase() in
            setOf("stop", "cancel", "stop listening", "goodbye", "that's all", "that’s all")
    }
}
