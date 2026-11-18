package app.alfred.salud

import java.io.IOException
import java.net.MalformedURLException
import java.net.URL
import java.security.GeneralSecurityException
import java.security.KeyStore
import java.security.cert.CertificateFactory
import javax.net.ssl.HttpsURLConnection
import javax.net.ssl.SSLContext
import javax.net.ssl.SSLSocketFactory
import javax.net.ssl.TrustManagerFactory

/** Envía los datos a Alfred por HTTPS, confiando solo en su certificado (incluido en la app). */
object Uploader {

    sealed interface Outcome {
        data object Sent : Outcome
        data class Failed(val reason: String) : Outcome
    }

    private val pinnedSocketFactory: SSLSocketFactory by lazy {
        val certificate = CertificateFactory.getInstance("X.509")
            .generateCertificate(BuildConfig.ALFRED_CERT_PEM.byteInputStream())
        val keyStore = KeyStore.getInstance(KeyStore.getDefaultType()).apply {
            load(null, null)
            setCertificateEntry("alfred", certificate)
        }
        val trust = TrustManagerFactory.getInstance(TrustManagerFactory.getDefaultAlgorithm())
            .apply { init(keyStore) }
        SSLContext.getInstance("TLS").apply { init(null, trust.trustManagers, null) }.socketFactory
    }

    fun send(json: String): Outcome {
        val url = try {
            URL(BuildConfig.ALFRED_URL)
        } catch (error: MalformedURLException) {
            null
        }
        if (url == null || url.protocol != "https" || BuildConfig.ALFRED_TOKEN.isEmpty()) {
            return Outcome.Failed("app compilada sin URL HTTPS o sin token")
        }
        return try {
            val connection = url.openConnection() as HttpsURLConnection
            try {
                connection.sslSocketFactory = pinnedSocketFactory
                connection.requestMethod = "POST"
                connection.connectTimeout = 10_000
                connection.readTimeout = 30_000
                connection.doOutput = true
                connection.setRequestProperty("Content-Type", "application/json")
                connection.setRequestProperty("Authorization", "Bearer ${BuildConfig.ALFRED_TOKEN}")
                connection.outputStream.use { it.write(json.toByteArray()) }
                val code = connection.responseCode
                if (code == 200) Outcome.Sent else Outcome.Failed("Alfred respondió $code")
            } finally {
                connection.disconnect()
            }
        } catch (error: IOException) {
            Outcome.Failed("sin conexión con Alfred (${error.javaClass.simpleName})")
        } catch (error: GeneralSecurityException) {
            Outcome.Failed("certificado no válido (${error.javaClass.simpleName})")
        }
    }
}
