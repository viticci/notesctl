// Entry point for the notesctl-paperkit-create executable.
//
// We must NOT block the main thread with a semaphore: PencilKit's PKReplicaManager
// dispatches work that needs the main run loop, so a blocking sem.wait() deadlocks.
// Instead run the async work and pump the run loop, exiting from inside the task.
import Foundation

@main
struct NotesctlPaperKitCreateCLI {
    static func main() {
        Task {
            await notesctlPaperKitCreateMain()
            exit(0)
        }
        RunLoop.main.run()
    }
}
