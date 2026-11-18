package app.alfred.salud

import android.content.Context
import androidx.core.content.edit
import androidx.health.connect.client.HealthConnectClient
import java.time.Instant
import java.time.LocalDate
import java.time.ZoneId
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext

/** Una sincronización: lee los días pendientes, los envía y recuerda hasta dónde llegó. */
object Sync {

    enum class Status { SENT, FAILED, NO_PERMISSIONS, UNAVAILABLE }

    data class Result(val status: Status, val message: String)

    private const val PREFS = "sync"
    private const val LAST_SENT_DAY = "last_sent_day"
    private const val LAST_SENT_AT = "last_sent_at"
    private const val LAST_ATTEMPT_AT = "last_attempt_at"
    private const val LAST_MESSAGE = "last_message"
    private const val SENT_READ_VERSION = "read_version"

    // Sube cuando cambia lo que se lee de Health Connect: el siguiente envío repite los 30 días
    // y Alfred sustituye lo que tenía de ellos
    private const val READ_VERSION = 3

    data class State(
        val lastSentDay: LocalDate?,
        val lastSentAt: Instant?,
        val lastAttemptAt: Instant?,
        val lastMessage: String?,
    )

    fun state(context: Context): State {
        val prefs = context.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
        fun instant(key: String) = prefs.getLong(key, 0).takeIf { it > 0 }?.let(Instant::ofEpochMilli)
        return State(
            prefs.getString(LAST_SENT_DAY, null)?.let(LocalDate::parse),
            instant(LAST_SENT_AT),
            instant(LAST_ATTEMPT_AT),
            prefs.getString(LAST_MESSAGE, null),
        )
    }

    suspend fun run(context: Context): Result {
        val result = try {
            attempt(context)
        } catch (error: SecurityException) {
            // Sin la lectura en segundo plano, Health Connect solo deja leer con la app abierta
            Result(Status.NO_PERMISSIONS, "Health Connect no permite leer ahora (${error.javaClass.simpleName})")
        } catch (error: CancellationException) {
            throw error
        } catch (error: Exception) {
            // Health Connect también falla con RemoteException, IOException o IllegalStateException
            // (servicio reiniciándose, cuota de lecturas): se reintenta como un envío fallido
            Result(Status.FAILED, "Health Connect no responde (${error.javaClass.simpleName})")
        }
        val now = System.currentTimeMillis()
        context.getSharedPreferences(PREFS, Context.MODE_PRIVATE).edit {
            putLong(LAST_ATTEMPT_AT, now)
            putString(LAST_MESSAGE, result.message)
        }
        return result
    }

    private suspend fun attempt(context: Context): Result {
        if (HealthConnectClient.getSdkStatus(context) != HealthConnectClient.SDK_AVAILABLE) {
            return Result(Status.UNAVAILABLE, "Health Connect no está disponible")
        }
        val client = HealthConnectClient.getOrCreate(context)
        val granted = client.permissionController.getGrantedPermissions()
        if (granted.none { it in HealthReader.READ_PERMISSIONS }) {
            return Result(Status.NO_PERMISSIONS, "Faltan los permisos de Health Connect")
        }
        val zone = ZoneId.systemDefault()
        val today = LocalDate.now(zone)
        val prefs = context.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
        val lastSent = state(context).lastSentDay.takeIf { prefs.getInt(SENT_READ_VERSION, 1) == READ_VERSION }
        val first = Contract.firstDay(lastSent, today)
        val days = HealthReader(client, zone).read(first, today, granted)
        val outcome = withContext(Dispatchers.IO) { Uploader.send(Contract.encode(days, zone)) }
        return when (outcome) {
            is Uploader.Outcome.Sent -> {
                prefs.edit {
                    putString(LAST_SENT_DAY, today.toString())
                    putInt(SENT_READ_VERSION, READ_VERSION)
                    putLong(LAST_SENT_AT, System.currentTimeMillis())
                }
                Result(Status.SENT, "Enviados ${days.size} días (del $first al $today)")
            }
            is Uploader.Outcome.Failed -> Result(Status.FAILED, "No enviado: ${outcome.reason}")
        }
    }
}
