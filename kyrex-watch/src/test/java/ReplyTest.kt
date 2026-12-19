package com.kyrex.watch

import org.junit.Assert.assertEquals
import org.junit.Test

class ReplyTest {
    @Test fun useSharedSpeechOnlyWhenSelectedAndConfigured() {
        assertEquals(Output.SHARED, outputFor(true, true, "openai", true))
        assertEquals(Output.SYSTEM, outputFor(true, true, "device", true))
        assertEquals(Output.UNAVAILABLE, outputFor(true, true, "openai", false))
        assertEquals(Output.UNAVAILABLE, outputFor(true, true, null, false))
        assertEquals(Output.UNAVAILABLE, outputFor(true, true, "unknown", true))
    }

    @Test fun noSpeechWhenMutedOrTyped() {
        for (engine in listOf("device", "openai", null)) {
            assertEquals(Output.SILENT, outputFor(true, false, engine, true))
            assertEquals(Output.SILENT, outputFor(false, true, engine, true))
        }
    }
}
