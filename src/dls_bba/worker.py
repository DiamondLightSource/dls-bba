import logging as log
import traceback
from collections.abc import Callable
from typing import Any

from dls_bba.algorithm import Algorithm
from dls_bba.beam_current import BeamCurrentCheck
from dls_bba.common import ALGORITHMS, setup_folders_and_logger
from dls_bba.components import Components, get_component_pairs
from dls_bba.datatypes import FullResults
from dls_bba.excite import cancel_all_oscillations
from dls_bba.machine import Configuration, Machine


class Worker:
    machine: Machine
    full_save_location: str
    components_pairs: list[list[Components]]
    starting_length: int
    algorithm: Algorithm
    question_callback: bool
    save_rawdata: Configuration
    save_results: Configuration
    results_list: list[FullResults]
    beam_current_decay: BeamCurrentCheck | None

    @classmethod
    async def create(
        cls,
        method: str,
        elements: list[str],
        question_callback: Callable[[str], bool],
        machine: Machine | None = None,
        folder_path: str | None = None,
        logger: log.Handler | None = None,
        extra_config_files: list[str] | None = None,
        additional_options: dict[str, Any] | None = None,
    ) -> None:
        """Initialise the worker and setup for performing a BBA.

        Args:
            method: The BBA method.
            elements: The elements to perform a BBA on.
            question_callback: The question function dependant on using the GUI or CLI.
            machine: A machine instance.
            folder_path: The save location folder path.
            logger: The GUI logger handler.
            extra_config_files: List of extra configuration files to load.
            additional_options: Dictionary of configuration overrides.
        """
        self = cls()
        if machine is not None:
            await machine.update_config(extra_config_files, additional_options)
            self.machine = machine
        else:
            self.machine = await Machine.create(extra_config_files, additional_options)

        if folder_path is None:
            folder_path = self.machine.config["SAVE_LOCATION"]

        self.full_save_location = setup_folders_and_logger(method, folder_path, logger)
        await self.machine.update_config(
            config_override_dict={"FULL_SAVE_LOCATION": self.full_save_location}
        )

        log.debug(f"Running {method} against {elements} results saved to {folder_path}")
        self.components_pairs = get_component_pairs(self.machine, elements)
        self.starting_length = len(self.components_pairs)
        if method not in ALGORITHMS:
            raise KeyError(
                f"Invalid BBA algorithm '{method}', please select one of: "
                f"{list(ALGORITHMS.keys())}"
            )
        else:
            self.algorithm = ALGORITHMS[method](self.machine)
        self.question_callback = question_callback
        self.save_rawdata = self.machine.config["SAVE_RAWDATA"]
        self.save_results = self.machine.config["SAVE_RESULTS"]
        self.results_list = []
        self.beam_current_decay = None
        log.debug("Worker initialised")
        return self

    async def start(self) -> None:
        """Start the BBA process."""
        log.debug("Worker Start Started.")
        await self.machine.check_feedbacks()
        await self.machine.save_and_zero_offsets(self.full_save_location)
        self.beam_current_decay = await BeamCurrentCheck.create(
            self.machine, self.question_callback
        )
        await self.beam_current_decay.check_beam_not_decayed()
        log.debug("Worker Start Finished.")

    async def work(self) -> float:
        """Complete an iteration of the BBA process.

        Returns:
            A fraction of the remaining BBA pairs over the total number of pairs.
        """
        # Select first pair and remove it from list.
        if not self.components_pairs:
            return 0.0
        log.debug("Work start")
        pair = self.components_pairs.pop(0)

        beam_current_drop = await BeamCurrentCheck.create(
            self.machine, self.question_callback
        )

        while True:
            await self.machine.check_feedbacks()
            rawdata = await self.algorithm.run(pair)

            if await beam_current_drop.check_beam_not_dropped():
                break

        if rawdata is not None:
            if self.save_rawdata:
                rawdata.save(self.full_save_location)

            results = self.algorithm.analyse(rawdata)
            if self.save_results:
                results.save(self.full_save_location)
            self.results_list.append(results)

        assert self.beam_current_decay is not None
        await self.beam_current_decay.check_beam_not_decayed()

        log.debug("Work end")
        return len(self.components_pairs) / self.starting_length

    async def finish(self, manual_stop: bool = False) -> None:
        """The process is finished.

        Args:
            manual_stop: Boolean to identify if this is a user requested stop, in which
                        case it is an early stop and we should not apply the results.
        """

        log.debug("Finishing")
        if not manual_stop and self.results_list:
            await self.algorithm.use_bba_offsets(
                self.results_list, self.full_save_location, self.question_callback
            )
        await cancel_all_oscillations(self.machine.config)
        await self.machine.restore_offsets(self.full_save_location)
        log.debug("Finished")

    async def forced_finish(self) -> None:
        """The process is finished (forced/unexpected)."""
        log.debug("Forced finish")
        self.algorithm.reformat_and_save_offsets(
            self.results_list, self.full_save_location
        )
        await cancel_all_oscillations(self.machine.config)
        await self.machine.restore_offsets(self.full_save_location)
        log.debug("Forced finish finished")

    def pause_worker(self) -> None:
        self.algorithm.pause_run()

    def resume_worker(self) -> None:
        self.algorithm.resume_run()

    def stop_worker(self) -> None:
        self.algorithm.stop_run()


def show_progress(left: float) -> None:
    """Log the percentage progress of the BBA.

    args:
        left: The fraction of work remaining.
    """
    log.info(f"{100 * left:.2f}% left")


async def run_worker(worker: Worker) -> None:
    """Run the BBA.

    args:
        worker: The worker to run BBA from.
    """
    try:
        await worker.start()
        fraction: float = 1.0
        while fraction > 0:
            fraction = await worker.work()
            show_progress(fraction)
        await worker.finish()
    except Exception:
        traceback.print_exc()
        await worker.forced_finish()


def ask_question(msg: str) -> bool:
    """The CLI callable for asking a question.

    Args:
        msg: The message you want to ask.

    Returns:
        A bool response.
    """
    while True:
        log.debug(f"Question: {msg}")
        response = input(msg).lower().strip()
        log.debug(f"User Response: {response}")
        if response in "yn":
            return response == "y"
        else:
            print("Please answer y or n")
