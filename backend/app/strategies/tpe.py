"""Trusted adaptive sampler. Only parameter digits and metrics enter Optuna.

A deterministic ask/tell replay reconstructs all RNG transitions, including
duplicate proposals, from the frozen spec and committed trial prefix. No pickle,
dynamic code, or user strategy execution occurs here.
"""
from math import isfinite
from random import Random

from app.strategies.optimization import SamplingTrace

DUPLICATE_LIMIT = 8


class TPEPlanner:
    def __init__(self,spec):
        import optuna
        if spec.method!="tpe" or spec.tpe is None or optuna.__version__!=spec.tpe.version:
            raise ValueError("Pinned Optuna version/configuration mismatch")
        if spec.tpe.algorithm!="1":
            raise ValueError("Unsupported TPE proposal algorithm")
        self.optuna=optuna
        self.spec=spec
        self.digits=tuple(len(a.values) for a in spec.axes)
        self.names=tuple(f"axis_{i}" for i in range(len(self.digits)))
        self.sampler=optuna.samplers.TPESampler(seed=spec.seed,n_startup_trials=spec.tpe.startup_trials)
        directions=["maximize","minimize"] if spec.pareto else [
            "minimize" if spec.objective=="max_drawdown_pct" else "maximize"]
        self.study=optuna.create_study(sampler=self.sampler,directions=directions,
                                      study_name="local-research")
        self.seen=set()
        self.pending=[]
        self.fallback_cursor=0
        self.fallback_rng=Random(spec.seed ^ 0x54_50_45)

    def _index(self,trial):
        result=0
        for name,radix in zip(self.names,self.digits,strict=True):
            result=result*radix+trial.suggest_categorical(name,list(range(radix)))
        return result

    def _params(self,index):
        params={}
        for name,radix in reversed(tuple(zip(self.names,self.digits,strict=True))):
            index,digit=divmod(index,radix)
            params[name]=digit
        return params

    def ask(self,check=lambda:None):
        if len(self.seen)>=self.spec.trial_count:
            raise ValueError("Unexpected adaptive proposal")
        # A dense search space can produce repeated categorical suggestions.
        # Reject duplicates without executing a sandbox, and use a bounded
        # deterministic fallback rather than running indefinitely.
        for duplicates in range(DUPLICATE_LIMIT):
            check()
            handle=self.study.ask()
            index=self._index(handle)
            if index not in self.seen:
                self.pending.append((handle,index,SamplingTrace(proposal_number=handle.number,
                                     duplicate_attempts=duplicates,fallback=False)))
                self.seen.add(index)
                return index
            self.study.tell(handle,state=self.optuna.trial.TrialState.FAIL)
        check()
        index=None
        for _ in range(DUPLICATE_LIMIT):
            candidate=self.fallback_rng.randrange(self.spec.cardinality)
            if candidate not in self.seen:
                index=candidate
                break
        if index is None:
            while self.fallback_cursor in self.seen:
                self.fallback_cursor+=1
            index=self.fallback_cursor
        if index>=self.spec.cardinality:
            raise ValueError("Adaptive search exhausted")
        self.study.enqueue_trial(self._params(index))
        handle=self.study.ask()
        if self._index(handle)!=index:
            raise ValueError("Unexpected queued TPE fallback")
        self.pending.append((handle,index,SamplingTrace(proposal_number=handle.number,
                             duplicate_attempts=DUPLICATE_LIMIT,fallback=True)))
        self.seen.add(index)
        return index

    def tell(self,trial):
        if not self.pending:
            raise ValueError("Missing adaptive proposal")
        handle,index,trace=self.pending[0]
        if trial.index!=index or trial.values!=self.spec.values_at(index):
            raise ValueError("Adaptive trial does not match pending proposal")
        if trial.sampling is not None and trial.sampling!=trace:
            raise ValueError("Saved Optuna proposal trace changed")
        metrics=(trial.return_pct,trial.max_drawdown_pct) if self.spec.pareto else (trial.score,)
        if trial.status=="completed" and all(v is not None and v.is_finite() and isfinite(float(v)) for v in metrics):
            self.study.tell(handle,[float(v) for v in metrics])
        else:
            # Ineligible candidates do not provide optimization targets.
            self.study.tell(handle,state=self.optuna.trial.TrialState.FAIL)
        self.pending.pop(0)
        return trial.model_copy(update={"sampling":trace})

    def ask_wave(self,check=lambda:None):
        if self.pending:
            raise ValueError("Previous TPE wave not completed")
        width=min(getattr(self.spec,"parallel_workers",1),self.spec.trial_count-len(self.seen))
        return tuple(self.ask(check) for _ in range(width))

    def restore(self,trials,check=lambda:None):
        # The frozen requested width, never the runtime worker limit, determines
        # ask/tell order. A crash may leave a partially committed wave.
        position=0
        while position<len(trials):
            wave=self.ask_wave(check)
            for index in wave:
                if position==len(trials):
                    return tuple(item[1] for item in self.pending)
                trial=trials[position]
                if trial.sampling is None or index!=trial.index:
                    raise ValueError("Saved Optuna candidate sequence changed")
                self.tell(trial)
                position+=1
        return ()
