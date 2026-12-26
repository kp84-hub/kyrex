package com.kyrex.chat

import org.junit.Assert.*
import org.junit.Test

class AppUpdatesTest {
    @Test fun retainedCertificateIsSha256() {
        assertTrue(AppUpdates.releaseCertificate.matches(Regex("([A-F0-9]{2}:){31}[A-F0-9]{2}")))
    }

    @Test fun onlyAcceptNewerVersionedApks() {
        val hash = "a".repeat(64)
        val apk = "Kyrex-12-$hash.apk"
        assertNull(AppUpdates.newest(listOf(apk, "Kyrex-13-bad.apk", "../$apk", "Kyrex-9999999999-$hash.apk"), 12))
        assertEquals(12 to apk, AppUpdates.newest(listOf(apk, "Kyrex-9-$hash.apk"), 5))
    }
}
