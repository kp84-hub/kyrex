plugins {
    id("com.android.application") version "8.10.1"
    id("org.jetbrains.kotlin.android") version "2.1.20"
}

val sharedAccount = tasks.register<Sync>("sharedAccount") {
    from("../kyrex-voice-android/app/src/main/java/com/kyrex/voice/VoiceAccount.kt")
    from("../kyrex-voice-android/app/src/main/java/com/kyrex/voice/CloudVoice.kt")
    into(layout.buildDirectory.dir("generated/voice"))
}
val watchBrand = tasks.register<Sync>("watchBrand") {
    from("../kyrex-chat/public/icons/icon-192.png") { rename { "kyrex_mark.png" } }
    into(layout.buildDirectory.dir("generated/watchBrand/drawable-nodpi"))
}
android {
    namespace = "com.kyrex.watch"
    compileSdk = 35
    defaultConfig {
        applicationId = "com.kyrex.watch"
        minSdk = 30
        targetSdk = 35
        versionCode = 3
        versionName = "0.3"
    }
    sourceSets["main"].java.srcDir(layout.buildDirectory.dir("generated/voice"))
    sourceSets["main"].res.srcDir(layout.buildDirectory.dir("generated/watchBrand"))
    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
}
tasks.named("preBuild") { dependsOn(sharedAccount, watchBrand) }
dependencies {
    implementation("androidx.wear.tiles:tiles:1.4.1")
    implementation("com.google.guava:guava:33.3.1-android")
    testImplementation("junit:junit:4.13.2")
}
