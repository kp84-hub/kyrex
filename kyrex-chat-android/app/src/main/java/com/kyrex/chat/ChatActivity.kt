package com.kyrex.chat

import android.app.AlertDialog
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import com.kyrex.pairing.IntegratedMessagesActivity
import com.google.androidbrowserhelper.trusted.LauncherActivity

class ChatActivity : LauncherActivity() {
    override fun shouldLaunchImmediately(): Boolean {
        if (intent.action != Intent.ACTION_MAIN) return true
        if (AppUpdates.nextInstall && offerParallelSetup()) return false
        return AppUpdates.onLaunch(this) { launchTwa() }
    }

    private fun offerParallelSetup(): Boolean {
        val prefs = getSharedPreferences("parallel_setup", MODE_PRIVATE)
        if (prefs.getBoolean("seen", false)) return false
        val original = "com.kyrex.chat"
        val status = packageManager.checkSignatures(packageName, original)
        val explanation = when (status) {
            PackageManager.SIGNATURE_NO_MATCH ->
                "Your older Kyrex has a different signing certificate. Kyrex Next can update separately while you keep it installed."
            PackageManager.SIGNATURE_MATCH ->
                "Both apps have the same signing certificate. You can keep using Kyrex while testing this installation."
            else -> "Kyrex Next has its own settings and updates."
        }
        fun seen() { prefs.edit().putBoolean("seen", true).apply() }
        AlertDialog.Builder(this).setTitle("Kyrex Next")
            .setMessage(explanation + "\n\nPair Google Messages here to check for readable texts before you transfer sync. You can also open Chat without changing your connections.")
            .setPositiveButton("Set up Messages") { _, _ ->
                seen()
                startActivity(Intent(this, IntegratedMessagesActivity::class.java))
                finish()
            }
            .setNegativeButton("Open Chat") { _, _ -> seen(); launchTwa() }
            .setOnCancelListener { finish() }
            .show()
        return true
    }

    // Incoming intents cannot select a different site or inject native actions.
    override fun getLaunchingUrl(): Uri {
        val base = Uri.parse(BuildConfig.CHAT_ORIGIN + "/").buildUpon()
        if (AppUpdates.nextInstall) base.appendQueryParameter("android_app", "next")
        if (intent.getBooleanExtra("voice_settings", false)) base.appendQueryParameter("settings", "voice")
        else intent.getStringExtra("voice_conversation")?.takeIf { Regex("[A-Za-z0-9_-]{1,100}").matches(it) }
            ?.let { base.appendQueryParameter("conversation", it) }
        return base.build()
    }
}
