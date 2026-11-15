import java.util.Properties
import org.jetbrains.kotlin.gradle.dsl.JvmTarget

plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

// URL, token y certificado de Alfred, y la firma: fuera de git, en android/local-secrets.properties
// (ver docs/OPERATIONS.md §5.N). Sin ese fichero la versión release no se puede firmar.
val secrets = Properties().apply {
    val file = rootProject.file("local-secrets.properties")
    if (file.exists()) file.inputStream().use { load(it) }
}

fun secret(name: String): String = secrets.getProperty(name) ?: ""

fun quoted(value: String): String =
    "\"" + value.replace("\\", "\\\\").replace("\"", "\\\"").replace("\n", "\\n") + "\""

android {
    namespace = "app.alfred.salud"
    compileSdk = 36

    defaultConfig {
        applicationId = "app.alfred.salud"
        minSdk = 34
        targetSdk = 36
        versionCode = 4
        versionName = "1.3"

        val certPath = secret("alfred.certPath")
        buildConfigField("String", "ALFRED_URL", quoted(secret("alfred.url")))
        buildConfigField("String", "ALFRED_TOKEN", quoted(secret("alfred.token")))
        buildConfigField(
            "String",
            "ALFRED_CERT_PEM",
            quoted(if (certPath.isNotEmpty()) file(certPath).readText() else ""),
        )
    }

    signingConfigs {
        create("release") {
            storeFile = secret("signing.storeFile").takeIf { it.isNotEmpty() }?.let { file(it) }
            storePassword = secret("signing.storePassword")
            keyAlias = secret("signing.keyAlias")
            keyPassword = secret("signing.keyPassword")
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = false
            signingConfig = signingConfigs.getByName("release")
        }
    }

    buildFeatures {
        buildConfig = true
    }

    lint {
        // App de un solo idioma: los textos van en el código, sin recursos traducibles
        disable += "SetTextI18n"
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
}

kotlin {
    compilerOptions {
        jvmTarget.set(JvmTarget.JVM_17)
    }
}

dependencies {
    // Solo librerías de Google: sin analítica, Firebase ni clientes HTTP de terceros
    implementation("androidx.health.connect:connect-client:1.1.0")
    implementation("androidx.work:work-runtime-ktx:2.12.0")
    implementation("androidx.activity:activity-ktx:1.13.0")
    testImplementation("junit:junit:4.13.2")
}
