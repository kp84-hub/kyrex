package com.kyrex.watch

import com.kyrex.watch.Conversation.Stage.*
import org.junit.Assert.*
import org.junit.Test

class ConversationTest {
    @Test fun stopInvalidatesNetworkAndMicCallbacks() {
        val c = Conversation()
        val old = c.begin()
        c.stop()
        val next = c.begin()
        assertFalse(c.advance(old, CONNECTING, LISTENING))
        assertTrue(c.current(next))
    }
    @Test fun noDoubleSubmitOrRearm() {
        val c = Conversation()
        val id = c.begin()
        assertTrue(c.advance(id, CONNECTING, LISTENING))
        assertTrue(c.advance(id, LISTENING, WAITING))
        assertFalse(c.advance(id, LISTENING, WAITING))
        assertNull(c.follow(id))
        assertTrue(c.advance(id, WAITING, SPEAKING))
        val next = c.follow(id)!!
        assertNull(c.follow(id))
        assertFalse(c.advance(id, LISTENING, WAITING))
        assertTrue(c.advance(next, LISTENING, WAITING))
        c.stop()
        assertNull(c.follow(next))
    }
    @Test fun voiceStopIsExact() {
        assertTrue(Conversation.stopWord("Stop listening!"))
        assertFalse(Conversation.stopWord("Stop the kitchen timer"))
    }
}
