请用上传的 Python 3.6.8 官方文档和实现，解释下面这份提问的运行结果，并给出适用于原作者环境的处理方案。

How to cancel all remaining tasks in gather if one fails?

In case one task of `gather` raises an exception, the others are still allowed to continue.

Well, that's not exactly what I need. I want to distinguish between errors that are fatal and need to cancel all remaining tasks, and errors that are not and instead should be logged while allowing other tasks to continue.

Here is my failed attempt to implement this:

```python
from asyncio import gather, get_event_loop, sleep

class ErrorThatShouldCancelOtherTasks(Exception):
	pass

async def my_sleep(secs):
	await sleep(secs)
	if secs == 5:
		raise ErrorThatShouldCancelOtherTasks('5 is forbidden!')
	print(f'Slept for {secs}secs.')

async def main():
	try:
		sleepers = gather(*[my_sleep(secs) for secs in [2, 5, 7]])
		await sleepers
	except ErrorThatShouldCancelOtherTasks:
		print('Fatal error; cancelling')
		sleepers.cancel()
	finally:
		await sleep(5)

get_event_loop().run_until_complete(main())
```

(the `finally await sleep` here is to prevent the interpreter from closing immediately, which would on its own cancel all tasks)

Oddly, calling `cancel` on the `gather` does not actually cancel it!

```
PS C:\Users\m> .\AppData\Local\Programs\Python\Python368\python.exe .\wtf.py
Slept for 2secs.
Fatal error; cancelling
Slept for 7secs.
```

I am very surprised by this behavior since it seems to be contradictory to [the documentation][1], which states:

> `asyncio.gather(*coros_or_futures, loop=None, return_exceptions=False)`

> Return a future aggregating results from the given coroutine objects or futures.

> (...)

> Cancellation: if the outer Future is cancelled, all children (that have not completed yet) are also cancelled. (...)

What am I missing here? How to cancel the remaining tasks?


  [1]: https://docs.python.org/3.6/library/asyncio-task.html#asyncio.gather