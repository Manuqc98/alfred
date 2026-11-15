package app.alfred.salud

import android.content.Intent
import android.os.Bundle
import android.widget.Button
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import androidx.activity.ComponentActivity
import androidx.health.connect.client.HealthConnectClient
import androidx.health.connect.client.HealthConnectFeatures
import androidx.health.connect.client.PermissionController
import androidx.lifecycle.lifecycleScope
import java.net.URL
import java.time.Instant
import java.time.ZoneId
import java.time.format.DateTimeFormatter
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.launch

/** Pantalla única: estado de Health Connect y de los envíos, permisos y «Sincronizar ahora». */
class MainActivity : ComponentActivity() {

    private lateinit var status: TextView

    private val requestPermissions =
        registerForActivityResult(PermissionController.createRequestPermissionResultContract()) {
            refresh()
        }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        val padding = (16 * resources.displayMetrics.density).toInt()
        status = TextView(this).apply { textSize = 16f }
        val content = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(padding, padding, padding, padding)
            addView(status)
            addView(button("Conceder permisos") {
                requestPermissions.launch(HealthReader.READ_PERMISSIONS + HealthReader.BACKGROUND_PERMISSION)
            })
            addView(button("Sincronizar ahora") { syncNow() })
            addView(button("Qué datos lee y adónde van") {
                startActivity(Intent(this@MainActivity, PrivacyActivity::class.java))
            })
        }
        setContentView(ScrollView(this).apply {
            fitsSystemWindows = true
            addView(content)
        })
        SyncWorker.schedule(this)
    }

    override fun onResume() {
        super.onResume()
        refresh()
    }

    private fun button(label: String, onClick: () -> Unit) =
        Button(this).apply {
            text = label
            setOnClickListener { onClick() }
        }

    private fun syncNow() {
        status.text = "Sincronizando…"
        // Con la app abierta, Health Connect permite leer aunque no haya lectura en segundo plano
        lifecycleScope.launch {
            Sync.run(this@MainActivity)
            refresh()
        }
    }

    private fun refresh() {
        lifecycleScope.launch {
            status.text = try {
                describe()
            } catch (error: CancellationException) {
                throw error
            } catch (error: Exception) {
                // Health Connect puede fallar (servicio reiniciándose): la pantalla lo dice y no se cierra
                "⚠️ No se pudo leer el estado de Health Connect (${error.javaClass.simpleName})."
            }
        }
    }

    private suspend fun describe(): String {
        val lines = mutableListOf<String>()
        if (HealthConnectClient.getSdkStatus(this) != HealthConnectClient.SDK_AVAILABLE) {
            lines += "⚠️ Health Connect no está disponible en este móvil."
        } else {
            val client = HealthConnectClient.getOrCreate(this)
            val granted = client.permissionController.getGrantedPermissions()
            val reads = HealthReader.READ_PERMISSIONS.count { it in granted }
            lines += "Permisos de lectura: $reads de ${HealthReader.READ_PERMISSIONS.size}"
            val background = client.features.getFeatureStatus(
                HealthConnectFeatures.FEATURE_READ_HEALTH_DATA_IN_BACKGROUND,
            ) == HealthConnectFeatures.FEATURE_STATUS_AVAILABLE
            lines += when {
                !background -> "⚠️ Este móvil no permite leer en segundo plano: abre la app para sincronizar."
                HealthReader.BACKGROUND_PERMISSION in granted -> "Lectura en segundo plano: concedida"
                else -> "⚠️ Lectura en segundo plano: sin conceder"
            }
        }
        val state = Sync.state(this)
        lines += ""
        lines += "Destino: ${runCatching { URL(BuildConfig.ALFRED_URL).host }.getOrDefault("sin configurar")}"
        lines += "Sincronización automática: 07:30 y 22:00, con Wi-Fi"
        lines += "Último envío correcto: ${format(state.lastSentAt)}"
        state.lastAttemptAt?.let { lines += "Último intento: ${format(it)} — ${state.lastMessage}" }
        return lines.joinToString("\n")
    }

    private fun format(moment: Instant?): String =
        moment?.atZone(ZoneId.systemDefault())?.format(DateTimeFormatter.ofPattern("dd/MM HH:mm")) ?: "ninguno"
}
