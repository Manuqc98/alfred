package app.alfred.salud

import android.os.Bundle
import android.widget.ScrollView
import android.widget.TextView
import androidx.activity.ComponentActivity

/** Qué lee la app y adónde lo envía. Health Connect la exige para conceder permisos. */
class PrivacyActivity : ComponentActivity() {

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        val padding = (16 * resources.displayMetrics.density).toInt()
        setContentView(ScrollView(this).apply {
            fitsSystemWindows = true
            addView(TextView(this@PrivacyActivity).apply {
                textSize = 16f
                setPadding(padding, padding, padding, padding)
                text = POLICY
            })
        })
    }

    private companion object {
        const val POLICY = """Alfred Salud lee de Health Connect, solo con permisos de lectura:
• Sueño y sus fases.
• Pulso, pulso en reposo y variabilidad (HRV).
• Pasos y calorías activas.
• Entrenos: solo su tipo y su horario, nunca títulos ni notas.

Todo se lee solo de Zepp, la app del reloj: lo que escriben otras apps, como Google Fit o Hevy, no sale del móvil.

Los envía cifrados únicamente a tu Alfred, en la red de tu casa, a las 07:30 y a las 22:00, o cuando pulsas «Sincronizar ahora».

La app no escribe ni borra nada en Health Connect, no guarda los datos en el móvil, no usa analítica ni servicios de terceros y no se incluye en la copia de seguridad de Google."""
    }
}
