// SPDX-License-Identifier: AGPL-3.0-or-later
package com.kyrex.pairing

import android.content.Intent
import android.net.Uri
import android.os.Bundle
import android.widget.Toast
import com.kyrex.chat.BuildConfig
import com.kyrex.chat.ChatActivity
import com.kyrex.chat.NativeSetup

class IntegratedMessagesActivity : MainActivity() {
    private var pending: Uri? = null
    override fun checkAppUpdates() = com.kyrex.chat.AppUpdates.check(this)
    override fun integratedChat() = true
    override fun connectIntegratedAccount() {
        if (integratedRuntime()?.ready() != true) {
            Toast.makeText(this, "Connect Google Messages first, then link it to Kyrex.", Toast.LENGTH_LONG).show()
            return
        }
        val runtime = integratedRuntime() ?: return
        if (!com.kyrex.chat.AppUpdates.nextInstall || runtime.linked()) {
            NativeSetup.start(this, "messages")
            return
        }
        val generation = runtime.generation()
        Toast.makeText(this, "Checking recent texts on this phone…", Toast.LENGTH_SHORT).show()
        runtime.checkLocalTexts { count, stats ->
            if (isFinishing || isDestroyed || runtime !== integratedRuntime()) return@checkLocalTexts
            val dialog = android.app.AlertDialog.Builder(this).setNegativeButton("Close", null)
            if (count == 0) {
                dialog.setTitle("No texts available yet")
                    .setMessage("$stats\n\nYour existing Kyrex account link is unchanged.")
            } else {
                dialog.setTitle("$count texts available")
                    .setMessage("$stats\n\nNothing was uploaded. If you approve the next screen, Messages sync will move to Kyrex Next. Your previous app will stop syncing. Sending stays off.")
                    .setPositiveButton("Continue") { _, _ ->
                        if (generation == runtime.generation() && runtime.ready() && runtime === integratedRuntime())
                            NativeSetup.start(this, "messages")
                        else Toast.makeText(this, "Connection changed. Try again.", Toast.LENGTH_LONG).show()
                    }
            }
            dialog.show()
        }
    }
    override fun openIntegratedChat() { startActivity(Intent(this, ChatActivity::class.java)); finish() }
    override fun forgetIntegratedConnection() { NativeSetup.cancel(this, "messages"); pending = null }
    override fun onCreate(savedInstanceState: Bundle?) {
        pending = intent?.data?.takeIf { it.path == "/complete" }
        super.onCreate(savedInstanceState)
    }
    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent); setIntent(intent)
        pending = intent.data?.takeIf { it.path == "/complete" }
        complete()
    }
    override fun onRuntimeReady() { complete() }
    override fun changed() { super.changed(); complete() }
    private fun complete() {
        val uri = pending ?: return
        val runtime = integratedRuntime() ?: return
        if (!runtime.ready() || !runtime.cloudLoaded) return
        pending = null; intent = Intent(this, IntegratedMessagesActivity::class.java)
        NativeSetup.finish(this, "messages", uri) { result ->
            integratedRuntime()?.linkCloudCredential(BuildConfig.CHAT_ORIGIN, result.getString("upload_token"))
        }
    }
}
