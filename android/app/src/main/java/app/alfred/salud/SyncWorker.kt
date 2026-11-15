package app.alfred.salud

import android.content.Context
import androidx.work.BackoffPolicy
import androidx.work.Constraints
import androidx.work.CoroutineWorker
import androidx.work.ExistingPeriodicWorkPolicy
import androidx.work.NetworkType
import androidx.work.PeriodicWorkRequestBuilder
import androidx.work.WorkManager
import androidx.work.WorkerParameters
import java.time.Duration
import java.time.LocalTime
import java.time.ZonedDateTime
import java.util.concurrent.TimeUnit

/** Sincronización programada: a las 07:30 (antes del briefing) y a las 22:00, con Wi-Fi. */
class SyncWorker(context: Context, params: WorkerParameters) : CoroutineWorker(context, params) {

    override suspend fun doWork(): Result = when (Sync.run(applicationContext).status) {
        Sync.Status.SENT -> Result.success()
        // Fuera de casa o Alfred parado: se reintenta con espera creciente y, si no, en la siguiente
        Sync.Status.FAILED -> if (runAttemptCount < MAX_RETRIES) Result.retry() else Result.failure()
        Sync.Status.NO_PERMISSIONS, Sync.Status.UNAVAILABLE -> Result.failure()
    }

    companion object {
        private const val MAX_RETRIES = 5
        private val TIMES = listOf(LocalTime.of(7, 30), LocalTime.of(22, 0))

        fun schedule(context: Context) {
            val now = ZonedDateTime.now()
            val constraints = Constraints.Builder()
                .setRequiredNetworkType(NetworkType.UNMETERED)
                .build()
            for (time in TIMES) {
                var next = now.with(time)
                if (!next.isAfter(now)) next = next.plusDays(1)
                val request = PeriodicWorkRequestBuilder<SyncWorker>(1, TimeUnit.DAYS)
                    .setInitialDelay(Duration.between(now, next))
                    .setConstraints(constraints)
                    .setBackoffCriteria(BackoffPolicy.EXPONENTIAL, Duration.ofMinutes(15))
                    .build()
                // KEEP: abrir la app no mueve la hora de las sincronizaciones ya programadas
                WorkManager.getInstance(context)
                    .enqueueUniquePeriodicWork("sync-$time", ExistingPeriodicWorkPolicy.KEEP, request)
            }
        }
    }
}
