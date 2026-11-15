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
import androidx.work.workDataOf
import java.time.Duration
import java.time.LocalTime
import java.time.ZonedDateTime
import java.util.concurrent.TimeUnit

/** Sincronización programada: a las 07:30 (antes del briefing) y a las 22:00, con Wi-Fi. */
class SyncWorker(context: Context, params: WorkerParameters) : CoroutineWorker(context, params) {

    override suspend fun doWork(): Result {
        val status = Sync.run(applicationContext).status
        // Fuera de casa o Alfred parado: se reintenta con espera creciente y, si no, en la siguiente
        val retry = status == Sync.Status.FAILED && runAttemptCount < MAX_RETRIES
        if (!retry) {
            // Una periódica de 24 h se desplaza una hora con cada cambio de hora: cada pasada fija
            // la siguiente a la hora local exacta
            inputData.getString(KEY_SLOT)?.let { slot ->
                enqueue(applicationContext, LocalTime.parse(slot), anchor = true)
            }
        }
        return when {
            status == Sync.Status.SENT -> Result.success()
            retry -> Result.retry()
            else -> Result.failure()
        }
    }

    companion object {
        private const val MAX_RETRIES = 5
        private const val KEY_SLOT = "slot"

        fun schedule(context: Context) {
            for (time in SyncSchedule.TIMES) enqueue(context, time, anchor = false)
        }

        /**
         * UPDATE no mueve la hora de una sincronización ya programada (abrir la app no la cambia),
         * pero sí deja en ella su hora local para que pueda volver a fijarse. Con `anchor`, la
         * siguiente pasada queda a la hora local exacta.
         */
        private fun enqueue(context: Context, time: LocalTime, anchor: Boolean) {
            val now = ZonedDateTime.now()
            val next = SyncSchedule.next(time, now)
            val constraints = Constraints.Builder()
                .setRequiredNetworkType(NetworkType.UNMETERED)
                .build()
            val request = PeriodicWorkRequestBuilder<SyncWorker>(1, TimeUnit.DAYS)
                .setInitialDelay(Duration.between(now, next))
                .setConstraints(constraints)
                .setBackoffCriteria(BackoffPolicy.EXPONENTIAL, Duration.ofMinutes(15))
                .setInputData(workDataOf(KEY_SLOT to time.toString()))
                .apply { if (anchor) setNextScheduleTimeOverride(next.toInstant().toEpochMilli()) }
                .build()
            WorkManager.getInstance(context)
                .enqueueUniquePeriodicWork("sync-$time", ExistingPeriodicWorkPolicy.UPDATE, request)
        }
    }
}
