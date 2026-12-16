(async () => {
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  const deadline = Date.now() + 10000;
  const waitFor = async fn => {
    while (Date.now() < deadline) {
      const v = fn();
      if (v) return v;
      await sleep(50);
    }
    throw new Error('timeout');
  };

  const nodesEl = await waitFor(() => {
    const el = document.querySelector('#nodes');
    return el && el.children.length > 0 ? el : null;
  });
  const boardSel = await waitFor(() => {
    const el = document.querySelector('#boardSel');
    return el && el.options && el.options.length > 0 ? el : null;
  });
  const towerToggle = await waitFor(() => document.querySelector('#towerToggle'));

  const tower = await waitFor(() => document.querySelector('#tower'));
  const cs = getComputedStyle(tower);
  if (!tower.hidden || cs.display !== "none") {
    throw new Error('tower not initially hidden');
  }

  const nodesCountBefore = nodesEl.children.length;
  const boardBefore = boardSel.value;

  towerToggle.click();

  await waitFor(() => {
    const pills = document.querySelectorAll('#tower #spine .rpill');
    return pills.length === 7 && tower.clientWidth > 0;
  });

  const spinePillCount = document.querySelectorAll('#tower #spine .rpill').length;

  towerToggle.click();

  await waitFor(() => {
    const cs2 = getComputedStyle(document.querySelector('#tower'));
    return document.querySelector('#tower').hidden || cs2.display === 'none' || cs2.visibility === 'hidden' || cs2.opacity === '0';
  });

  const nodesCountAfter = document.querySelector('#nodes').children.length;
  const boardAfter = document.querySelector('#boardSel').value;

  return {
    nodesCountBefore,
    nodesCountAfter,
    spinePillCount,
    sameBoard: boardBefore === boardAfter,
    sameNodes: nodesCountBefore === nodesCountAfter
  };
})()
