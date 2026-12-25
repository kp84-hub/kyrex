package com.kyrex.chat

import android.app.Activity
import android.app.AlertDialog
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.provider.Settings
import androidx.core.content.FileProvider
import org.json.JSONObject
import java.io.File
import java.net.URL
import java.security.MessageDigest
import java.util.concurrent.Executors
import javax.net.ssl.HttpsURLConnection

internal object AppUpdates {
    const val releaseCertificate = "43:3A:5D:D5:89:14:9D:22:A2:B1:CA:D8:16:61:07:39:08:89:5D:C9:34:03:9A:6B:10:5F:49:C1:E8:5D:BE:BA"
    private const val FEED = "https://api.github.com/repos/kp84-hub/kyrex/releases/tags/android-chat"
    private const val MAX = 200 * 1024 * 1024
    private val worker = Executors.newSingleThreadExecutor()
    private fun prefs(c: Context) = c.getSharedPreferences("app_updates", Context.MODE_PRIVATE)
    private val pattern = Regex("Kyrex-([1-9][0-9]{0,9})-([a-f0-9]{64})[.]apk")

    internal fun newest(names: List<String>, installed: Int) = names.mapNotNull { name ->
        val code = pattern.matchEntire(name)?.groupValues?.get(1)?.toIntOrNull()
        if (code != null && code > installed) code to name else null
    }.maxByOrNull { it.first }

    private fun read(url: String, limit: Int, output: java.io.OutputStream) {
        val connection = URL(url).openConnection() as HttpsURLConnection
        try {
            connection.connectTimeout = 10000
            connection.readTimeout = 30000
            connection.useCaches = false
            connection.setRequestProperty("User-Agent", "Kyrex-Android")
            require(connection.responseCode == 200 && connection.url.protocol == "https")
            connection.inputStream.use { input ->
                val buffer = ByteArray(32768)
                var total = 0
                while (true) {
                    val n = input.read(buffer)
                    if (n < 0) break
                    total += n
                    require(total <= limit)
                    output.write(buffer, 0, n)
                }
            }
        } finally { connection.disconnect() }
    }

    // Refresh in the background. Never hold up a Chat launch for network I/O.
    fun onLaunch(a: Activity, proceed: () -> Unit): Boolean {
        val p = prefs(a)
        if (System.currentTimeMillis() - p.getLong("checked", 0) !in 0L..21600000L) check(a, false)
        val update = newest(listOf(p.getString("asset", "").orEmpty()), BuildConfig.VERSION_CODE) ?: return true
        if (System.currentTimeMillis() < p.getLong("later", 0)) return true
        offer(a, update, proceed)
        return false
    }

    fun check(a: Activity, manual: Boolean = true) {
        val p = prefs(a)
        if (manual) android.widget.Toast.makeText(a, "Checking Kyrex updates…", android.widget.Toast.LENGTH_SHORT).show()
        worker.execute {
            val result = runCatching {
                val bytes = java.io.ByteArrayOutputStream()
                read(FEED, 512000, bytes)
                val assets = JSONObject(bytes.toString("UTF-8")).getJSONArray("assets")
                val names = (0 until assets.length()).map { assets.getJSONObject(it).getString("name") }
                require(names.any { pattern.matches(it) })
                newest(names, BuildConfig.VERSION_CODE).also {
                    p.edit().putString("asset", it?.second).putLong("checked", System.currentTimeMillis()).apply()
                }
            }
            if (manual) a.runOnUiThread {
                if (!a.isFinishing && !a.isDestroyed) {
                    val update = result.getOrNull()
                    if (update != null) offer(a, update) {}
                    else AlertDialog.Builder(a).setTitle("Kyrex " + BuildConfig.VERSION_NAME)
                        .setMessage(if (result.isFailure) "Couldn’t check for updates. Try again later." else "You’re up to date.")
                        .setPositiveButton("OK", null).show()
                }
            }
        }
    }

    private fun offer(a: Activity, update: Pair<Int, String>, done: () -> Unit) {
        fun later() {
            prefs(a).edit().putLong("later", System.currentTimeMillis() + 86400000L).apply()
            done()
        }
        AlertDialog.Builder(a).setTitle("Kyrex update available")
            .setMessage("Download build " + update.first + "? Android will ask before installing.")
            .setNegativeButton("Later") { _, _ -> later() }.setOnCancelListener { later() }
            .setPositiveButton("Download") { _, _ -> download(a, update, done) }.show()
    }

    private fun download(a: Activity, update: Pair<Int, String>, done: () -> Unit) {
        val wait = AlertDialog.Builder(a).setMessage("Downloading and verifying Kyrex…")
            .setCancelable(false).setNegativeButton("Hide", null).show()
        worker.execute {
            val file = File(a.cacheDir, "updates/" + update.second)
            val result = runCatching {
                file.parentFile?.mkdirs()
                val digest = MessageDigest.getInstance("SHA-256")
                if (!file.exists()) {
                    val temp = File.createTempFile("kyrex", ".part", file.parentFile)
                    try {
                        temp.outputStream().use { read(BuildConfig.SOURCE_URL + "/releases/download/android-chat/" + update.second, MAX, it) }
                        require(temp.renameTo(file))
                    } finally { temp.delete() }
                }
                file.inputStream().use { input ->
                    val buf = ByteArray(32768)
                    while (true) {
                        val n = input.read(buf)
                        if (n < 0) break
                        digest.update(buf, 0, n)
                    }
                }
                val hash = digest.digest().joinToString("") { "%02x".format(it) }
                require(update.second == "Kyrex-" + update.first + "-" + hash + ".apk")
                val pm = a.packageManager
                val flags = PackageManager.GET_SIGNING_CERTIFICATES
                val current = pm.getPackageInfo(a.packageName, flags)
                val apk = requireNotNull(pm.getPackageArchiveInfo(file.path, flags))
                require(apk.packageName == a.packageName && apk.longVersionCode == update.first.toLong() &&
                    apk.longVersionCode > current.longVersionCode)
                val trusted = requireNotNull(current.signingInfo).apkContentsSigners.toSet()
                if (trusted.isEmpty() || trusted != requireNotNull(apk.signingInfo).apkContentsSigners.toSet())
                    throw SecurityException("Signer mismatch")
                file.parentFile?.listFiles()?.filter { it != file }?.forEach { it.delete() }
            }
            if (result.isFailure) file.delete()
            a.runOnUiThread {
                if (!a.isDestroyed && !a.isFinishing && wait.isShowing) {
                    wait.dismiss()
                    val error = result.exceptionOrNull()
                    val dialog = AlertDialog.Builder(a).setTitle("Kyrex update")
                        .setOnCancelListener { done() }.setNegativeButton("Close") { _, _ -> done() }
                    when {
                        error is SecurityException -> dialog.setMessage("Signing key mismatch. Keep your installed app and pairing. Open Connections → Check for updates to see your certificate.")
                        error != null -> dialog.setMessage("Download or verification failed. Your app is unchanged. Try again later.")
                        !a.packageManager.canRequestPackageInstalls() -> dialog
                            .setMessage("Allow installs from Kyrex, then return to Kyrex Chat and check for updates again.")
                            .setPositiveButton("Settings") { _, _ ->
                                open(a, Intent(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES, Uri.parse("package:" + a.packageName)))
                                if (a is ChatActivity) a.finish() else done()
                            }
                        else -> dialog.setMessage("Verified build " + update.first + ". Install now?")
                            .setPositiveButton("Install") { _, _ ->
                                val uri = FileProvider.getUriForFile(a, a.packageName + ".updates", file)
                                open(a, Intent(Intent.ACTION_VIEW).setDataAndType(uri, "application/vnd.android.package-archive")
                                    .addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION))
                                if (a is ChatActivity) a.finish() else done()
                            }
                    }
                    dialog.show()
                }
            }
        }
        wait.getButton(AlertDialog.BUTTON_NEGATIVE).setOnClickListener { wait.dismiss(); done() }
    }

    private fun open(a: Activity, intent: Intent) {
        runCatching { a.startActivity(intent) }.onFailure {
            android.widget.Toast.makeText(a, "Android couldn’t open this screen.", android.widget.Toast.LENGTH_LONG).show()
        }
    }
}
