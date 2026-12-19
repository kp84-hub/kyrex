plugins {
    id("com.android.application") version "8.10.1"
    id("org.jetbrains.kotlin.android") version "2.1.20"
}

val sharedAccount = tasks.register<Sync>("sharedAccount") {
    from("../kyrex-voice-android/app/src/main/java/com/kyrex/voice/VoiceAccount.kt")
    from("../kyrex-voice-android/app/src/main/java/com/kyrex/voice/CloudVoice.kt")
    into(layout.buildDirectory.dir("generated/voice"))
}
android {
    namespace = "com.kyrex.watch"
    compileSdk = 35
    defaultConfig {
        applicationId = "com.kyrex.watch"
        minSdk = 30
        targetSdk = 35
        versionCode = 2
        versionName = "0.2"
    }
    sourceSets["main"].java.srcDir(layout.buildDirectory.dir("generated/voice"))
    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
}
tasks.named("preBuild") { dependsOn(sharedAccount) }
dependencies {
    implementation("androidx.wear.tiles:tiles:1.4.1")
    implementation("com.google.guava:guava:33.3.1-android")
    testImplementation("junit:junit:4.13.2")
}
