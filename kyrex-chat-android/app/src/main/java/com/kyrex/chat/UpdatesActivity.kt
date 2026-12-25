package com.kyrex.chat

import android.app.Activity
import android.content.pm.PackageManager
import android.os.Bundle
import android.view.Gravity
import android.widget.Button
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import java.security.MessageDigest

/** One fixed release feed. Incoming links cannot select an APK or initiate installation. */
class UpdatesActivity : Activity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        title = "Kyrex Chat updates"
        val pad = (24 * resources.displayMetrics.density).toInt()
        val panel = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(pad, pad, pad, pad)
            gravity = Gravity.CENTER_HORIZONTAL
        }
        fun label(value: String, size: Float) {
            panel.addView(TextView(this).apply {
                text = value
                textSize = size
                setPadding(0, 0, 0, pad)
                setTextIsSelectable(true)
            })
        }
        label("Kyrex Chat", 26f)
        label("Version " + BuildConfig.VERSION_NAME + " · Build " + BuildConfig.VERSION_CODE, 17f)
        val signer = packageManager.getPackageInfo(packageName, PackageManager.GET_SIGNING_CERTIFICATES)
            .signingInfo?.apkContentsSigners?.singleOrNull()
        val fingerprint = signer?.let {
            MessageDigest.getInstance("SHA-256").digest(it.toByteArray())
                .joinToString(":") { byte -> "%02X".format(byte) }
        }
        if (fingerprint == AppUpdates.releaseCertificate) {
            panel.addView(Button(this).apply {
                text = "Check again"
                setOnClickListener { AppUpdates.check(this@UpdatesActivity) }
            })
        } else {
            label("This build doesn’t match the Kyrex Chat release certificate. Keep the app installed to preserve your connections.", 16f)
        }
        panel.addView(Button(this).apply {
            text = "Back to Kyrex Chat"
            setOnClickListener { finish() }
        })
        if (fingerprint != null) label("Signing certificate (SHA-256)\n" + fingerprint, 13f)
        setContentView(ScrollView(this).apply { addView(panel) })
        if (savedInstanceState == null && fingerprint == AppUpdates.releaseCertificate) AppUpdates.check(this)
    }
}
